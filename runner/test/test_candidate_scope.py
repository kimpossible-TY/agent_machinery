"""Regression tests for candidate-only merge review scope (split A1).

Covers: certain current-PR downstream separation, preservation for other /
ambiguous PRs and real status-posting defects, original-task immutability,
and structured blocking of malformed checkpoint acceptance.
"""

import tempfile
import unittest
from pathlib import Path

from omb_runner.config import RunnerConfig
from omb_runner.review_scope import (
    BRANCH_REVIEW_AGGREGATE_ACCEPTANCE,
    VERIFIER_SCOPE_ACCEPTANCE,
    MalformedCheckpointError,
    acceptance_errors,
    checkpoint_acceptance_errors,
    current_pr_number,
    is_pure_downstream_outcome,
    verifier_task,
)
from omb_runner.verifiers.code_review import _run_code_review_deep


def branch_ctx(acceptance, goal="verify the diff", **extra):
    ctx = {
        "merge_candidate": {"base_sha": "b" * 40, "candidate_sha": "c" * 40},
        "task_snapshot": {
            "task_id": "BRANCH-REVIEW",
            "title": "Branch review",
            "goal": goal,
            "acceptance": acceptance,
            "write_paths": ["src/x.py"],
        },
    }
    ctx.update(extra)
    return ctx


def deliver_ctx(acceptance, goal="ship it", **extra):
    ctx = branch_ctx(acceptance, goal=goal)
    ctx["task_snapshot"]["task_id"] = "pr-38-work"
    ctx.update({"deliver_mode": True, "deliver_pr": 38, "deliver_base_ref": "main"})
    ctx.update(extra)
    return ctx


class AcceptanceValidationTests(unittest.TestCase):
    def test_valid_acceptance_is_unchanged(self):
        self.assertEqual(acceptance_errors({"acceptance": ["a", "b"]}), [])

    def test_missing_string_and_bad_items_are_structured_errors(self):
        cases = [
            {},
            {"acceptance": "check the diff"},
            {"acceptance": 3},
            {"acceptance": []},
            {"acceptance": ["ok", 7]},
            {"acceptance": ["ok", "  "]},
            {"acceptance": ["ok", None]},
            None,
            "nope",
        ]
        for task in cases:
            with self.subTest(task=task):
                self.assertTrue(acceptance_errors(task))

    def test_string_acceptance_is_not_split_into_characters(self):
        ctx = branch_ctx("check the diff")
        with self.assertRaises(MalformedCheckpointError):
            verifier_task(ctx)
        self.assertTrue(checkpoint_acceptance_errors(ctx))


class CurrentPrIdentityTests(unittest.TestCase):
    def test_structured_sources_only(self):
        self.assertEqual(current_pr_number(deliver_ctx([])), 38)

    def test_free_text_and_ambiguous_sources_yield_unknown(self):
        # Acceptance/goal text mentioning another PR must not identify it.
        ctx = branch_ctx(["PR #99 has not been merged yet"], goal="merge PR #99")
        self.assertIsNone(current_pr_number(ctx))
        # Disagreeing structured sources are ambiguous.
        ambiguous = deliver_ctx([])
        ambiguous["task_snapshot"]["task_id"] = "pr-99-work"
        self.assertIsNone(current_pr_number(ambiguous))


class ProjectionTests(unittest.TestCase):
    def test_current_pr_downstream_removed_other_pr_preserved(self):
        ctx = deliver_ctx([
            "All --stage merge tests and verifiers pass for PR #38 against main",
            "PR #38 has not been merged yet",
            "PR #99 has not been merged yet",
            "Verify status posting in src/status.py preserves errors",
            "Run the candidate tests",
        ])
        projected = verifier_task(ctx)
        self.assertEqual(projected["acceptance"], [
            "PR #99 has not been merged yet",
            "Verify status posting in src/status.py preserves errors",
            "Run the candidate tests",
            VERIFIER_SCOPE_ACCEPTANCE,
        ])
        # Original task / list untouched.
        self.assertEqual(ctx["task_snapshot"]["acceptance"][1], "PR #38 has not been merged yet")
        self.assertEqual(len(ctx["task_snapshot"]["acceptance"]), 5)

    def test_branch_review_without_pr_preserves_numbered_outcome(self):
        ctx = branch_ctx([
            BRANCH_REVIEW_AGGREGATE_ACCEPTANCE,
            "PR #99 has not been merged yet",
            "PR 병합이 완료되지 않았습니다",
            "check the diff",
        ])
        projected = verifier_task(ctx)
        # Numbered predecessor requirement survives; the runner-synthetic
        # aggregate is separated and the verification obligation remains.
        self.assertIn("PR #99 has not been merged yet", projected["acceptance"])
        self.assertNotIn(BRANCH_REVIEW_AGGREGATE_ACCEPTANCE, projected["acceptance"])
        self.assertIn("check the diff", projected["acceptance"])
        self.assertIn(VERIFIER_SCOPE_ACCEPTANCE, projected["acceptance"])

    def test_ambiguous_pr_preserves_numbered_outcome(self):
        ctx = deliver_ctx(["PR #38 has not been merged yet", "check the diff"])
        ctx["task_snapshot"]["task_id"] = "pr-7-work"
        projected = verifier_task(ctx)
        self.assertIn("PR #38 has not been merged yet", projected["acceptance"])

    def test_self_scoped_unnumbered_outcome_removed_when_pr_unknown(self):
        ctx = branch_ctx(["이번 실행에서 PR 병합이 완료되지 않았습니다", "check the diff"])
        projected = verifier_task(ctx)
        self.assertEqual(projected["acceptance"], ["check the diff", VERIFIER_SCOPE_ACCEPTANCE])

    def test_real_status_posting_defect_and_mixed_items_preserved(self):
        defects = [
            "BLOCKER: src/status.py:34 status posting code drops the merge result",
            "omb-runner/merge 상태 게시 구현이 PR 병합을 깨뜨려 완료되지 않았습니다",
            "PR #38 has not been merged and src/status.py:34 drops errors",
        ]
        for text in defects:
            with self.subTest(text=text):
                self.assertFalse(is_pure_downstream_outcome(text, instruction=True))
        ctx = deliver_ctx([*defects, "check the diff"])
        projected = verifier_task(ctx)
        for text in defects:
            self.assertIn(text, projected["acceptance"])

    def test_goal_separated_only_when_certain_and_pure(self):
        ctx = deliver_ctx(["check the diff"], goal="PR #38 has not been merged yet")
        self.assertNotEqual(verifier_task(ctx)["goal"], "PR #38 has not been merged yet")
        ctx = deliver_ctx(["check the diff"], goal="PR #99 has not been merged yet")
        self.assertEqual(verifier_task(ctx)["goal"], "PR #99 has not been merged yet")

    def test_non_merge_task_returned_unchanged(self):
        task = {"goal": "g", "acceptance": ["PR #38 has not been merged yet"]}
        ctx = {"task_snapshot": task}
        self.assertEqual(verifier_task(ctx), task)

    def test_en_and_ko_pure_outcome_forms(self):
        for text in (
            "PR #38 has not been merged yet.",
            "merge status was not published",
            "PR #38 merge was not verified",
            "PR #38이 병합되지 않았습니다",
            "상태 게시가 완료되지 않았습니다",
            "상태 게시와 PR 병합이 완료되지 않았습니다",
        ):
            with self.subTest(text=text):
                self.assertTrue(is_pure_downstream_outcome(text))

    def test_ko_followup_instruction_forms_table(self):
        # (text, pure as instruction, removed for current PR #38)
        current_pr_rows = [
            "PR 병합 완료 여부를 확인하라",
            "PR #38 병합 완료 여부를 확인하라",
            "PR 병합 완료 여부를 확인해 주세요",
            "상태 게시 완료 여부를 확인하라",
        ]
        for text in current_pr_rows:
            with self.subTest(text=text, case="pure_instruction"):
                self.assertTrue(is_pure_downstream_outcome(text, instruction=True))
                self.assertFalse(is_pure_downstream_outcome(text))
            with self.subTest(text=text, case="current_pr_removed"):
                projected = verifier_task(deliver_ctx([text, "check the diff"]))
                self.assertEqual(
                    projected["acceptance"],
                    ["check the diff", VERIFIER_SCOPE_ACCEPTANCE],
                )
            with self.subTest(text=text, case="unknown_target_preserved"):
                projected = verifier_task(branch_ctx([text, "check the diff"]))
                self.assertIn(text, projected["acceptance"])

        # Other PR: pure instruction, but preserved because it is not #38.
        for text in (
            "PR #99 병합 완료 여부를 확인하라",
            "PR #99 병합 완료 여부를 확인해 주세요",
        ):
            with self.subTest(text=text, case="other_pr_preserved"):
                self.assertTrue(is_pure_downstream_outcome(text, instruction=True))
                projected = verifier_task(deliver_ctx([text, "check the diff"]))
                self.assertIn(text, projected["acceptance"])

        # Real defect / mixed requests mentioning the outcome are not pure.
        for text in (
            "PR #38 병합 완료 여부를 확인하라: src/status.py:34 상태 게시 코드가 오류를 버린다",
            "상태 게시 완료 여부를 확인하라 (src/status.py:34 상태 게시 코드 오류)",
            "PR 병합 완료 여부를 확인하라 그리고 후보 테스트를 실행하라",
            "상태 게시 코드가 PR 병합을 깨뜨려 완료되지 않았습니다",
        ):
            with self.subTest(text=text, case="defect_or_mixed_preserved"):
                self.assertFalse(is_pure_downstream_outcome(text, instruction=True))
                projected = verifier_task(deliver_ctx([text, "check the diff"]))
                self.assertIn(text, projected["acceptance"])


class MalformedCheckpointIntegrationTests(unittest.TestCase):
    def _run_deep(self, ctx):
        with tempfile.TemporaryDirectory() as tmp:
            config = RunnerConfig(state_dir=Path(tmp), db_path=Path(tmp) / "db.sqlite3")
            run = {
                "run_id": "r1", "task_id": "BRANCH-REVIEW",
                "repo_root": tmp, "base_sha": "b" * 40, "current_sha": "c" * 40,
            }

            def forbidden(*args, **kwargs):
                raise AssertionError("candidate/model must not run for malformed checkpoint")

            records, status, _ = _run_code_review_deep(
                None, config, run, ctx, {"role": "code-reviewer"},
                pick_candidate_fn=forbidden, next_attempt_fn=forbidden,
                now_fn=lambda: 0,
            )
            return records, status, ctx["verification_results"]["code-reviewer"]

    def test_deep_review_blocks_structurally_without_running_finders(self):
        # Missing/None/wrong-type task_snapshot and missing/bad acceptance in a
        # restored merge checkpoint must all be blocked by the common
        # checkpoint_acceptance_errors validation before any Finder/model call
        # (pick_candidate_fn/next_attempt_fn raise if reached), never KeyError.
        cases = [
            ("missing_task_snapshot", lambda c: c.pop("task_snapshot"),
             "task_snapshot_not_object"),
            ("none_task_snapshot", lambda c: c.update(task_snapshot=None),
             "task_snapshot_not_object"),
            ("string_task_snapshot", lambda c: c.update(task_snapshot="nope"),
             "task_snapshot_not_object"),
            ("list_task_snapshot", lambda c: c.update(task_snapshot=["nope"]),
             "task_snapshot_not_object"),
            ("int_task_snapshot", lambda c: c.update(task_snapshot=3),
             "task_snapshot_not_object"),
            ("missing_acceptance", lambda c: c.update(task_snapshot={"task_id": "BRANCH-REVIEW"}),
             "malformed_merge_checkpoint_acceptance:missing"),
            ("string_acceptance", lambda c: c.update(task_snapshot={
                "task_id": "BRANCH-REVIEW", "acceptance": "check the diff"}),
             "malformed_merge_checkpoint_acceptance:not_a_list"),
            ("none_acceptance", lambda c: c.update(task_snapshot={
                "task_id": "BRANCH-REVIEW", "acceptance": None}),
             "malformed_merge_checkpoint_acceptance:not_a_list"),
        ]
        for label, mutate, expected in cases:
            with self.subTest(case=label):
                ctx = branch_ctx(["check the diff"])
                mutate(ctx)
                records, status, entry = self._run_deep(ctx)
                self.assertEqual((records, status), ([], "done"))
                self.assertEqual(entry["verdict"], "unverified")
                self.assertEqual(entry["incomplete_reason"],
                                 "malformed_merge_checkpoint_acceptance")
                self.assertTrue(any(
                    "malformed_merge_checkpoint_acceptance" in item and expected in item
                    for item in entry["findings"]
                ), entry)
                self.assertTrue(any(
                    "malformed_merge_checkpoint_acceptance" in item and expected in item
                    for item in entry["unverified_items"]
                ), entry)

    def test_valid_merge_checkpoint_passes_malformed_gate(self):
        # Contrast: a well-formed merge checkpoint is not blocked as
        # malformed; it proceeds past validation (here to the diff stage of
        # this non-git fixture) instead of the malformed-checkpoint block.
        ctx = branch_ctx(["check the diff"])
        self.assertEqual(checkpoint_acceptance_errors(ctx), [])
        records, status, entry = self._run_deep(ctx)
        self.assertEqual((records, status), ([], "done"))
        self.assertNotIn("malformed_merge_checkpoint_acceptance",
                         entry.get("incomplete_reason") or "")
        self.assertFalse(any(
            "malformed_merge_checkpoint_acceptance" in item
            for item in entry["findings"]
        ), entry)


if __name__ == "__main__":
    unittest.main()
