"""Regression boundary tests for stored GATING evidence and malformed deep reviews."""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from runner_test_case import IsolatedRunnerTestCase

from omb_runner import state_machine, store
from omb_runner.config import RunnerConfig
from omb_runner.review_scope import (
    MALFORMED_ACCEPTANCE_PREFIX,
    MALFORMED_EVIDENCE_PREFIX,
    MALFORMED_VERIFICATION_PREFIX,
    checkpoint_evidence_errors,
)
from omb_runner.verifiers.code_review import _run_code_review_deep


class GatingEvidenceBoundaryTests(IsolatedRunnerTestCase):
    def _setup_gating(self, tmp, ctx, *, max_retries=2):
        config = RunnerConfig(state_dir=Path(tmp) / "state", db_path=Path(tmp) / "db.sqlite3")
        conn = store.connect(config.db_path)
        store.create_run(
            conn, run_id="run-evidence", plan_id="p1", task_id="BRANCH-REVIEW",
            repo_root=tmp, base_sha="b" * 40,
            authorized=True, max_retries=max_retries, context=ctx, now=100,
        )
        run = None
        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING"):
            run = store.commit_step(
                conn, "run-evidence", next_state=state, reason="setup",
                context=dict(run["context"]) if run else ctx,
                current_sha="c" * 40, now=101,
            )
        return config, conn, run

    def _base_ctx(self, **extra):
        ctx = {
            "task_snapshot": {
                "task_id": "BRANCH-REVIEW", "goal": "verify",
                "acceptance": ["check the diff"], "write_paths": [], "resources": [],
            },
            "verification_specs": [],
            "verification_results": {},
            "review_only": True,
        }
        ctx.update(extra)
        return ctx

    def _call_gating(self, tmp, ctx):
        config, conn, run = self._setup_gating(tmp, ctx)
        try:
            with mock.patch.object(
                state_machine, "_run_dir",
                side_effect=AssertionError("malformed evidence must block before gate work"),
            ), mock.patch.object(
                state_machine.integrations, "repo_status",
                side_effect=AssertionError("repo_status must not run"),
            ), mock.patch.object(
                state_machine.integrations, "run_verification_command",
                side_effect=AssertionError("verification command must not run"),
            ), mock.patch.object(
                state_machine, "_verification_preflight",
                side_effect=AssertionError("preflight must not run"),
            ), mock.patch.object(
                state_machine, "run_cli",
                side_effect=AssertionError("model must not run"),
            ):
                out = state_machine._handle_gating(conn, config, run, now_fn=lambda: 200)
            event = store.list_transition_events(conn, "run-evidence")[-1]
            return out, event
        finally:
            conn.close()

    def test_gating_blocks_wrong_merge_candidate_containers_without_side_effects(self):
        cases = (
            ("string", "malformed"),
            ("int", 7),
            ("list", ["malformed"]),
            ("null", None),
            ("false", False),
            ("zero", 0),
            ("empty_string", ""),
            ("empty_list", []),
            ("empty_dict", {}),
            ("missing_candidate_sha", {"base_sha": "b" * 40}),
            ("non_string_candidate_sha", {
                "base_sha": "b" * 40, "candidate_sha": 7,
            }),
        )
        for label, bad in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                ctx = self._base_ctx(merge_candidate=bad)
                out, event = self._call_gating(tmp, ctx)
                self.assertEqual(out["state"], "BLOCKED", out)
                self.assertEqual(event["reason"], MALFORMED_EVIDENCE_PREFIX)
                self.assertEqual(out["context"]["merge_candidate"], bad)
                self.assertTrue(any(
                    "merge_candidate" in error
                    for error in out["context"]["checkpoint_evidence_errors"]
                ), out["context"]["checkpoint_evidence_errors"])
                self.assertNotIn("gate_summary", out["context"])

    def test_gating_blocks_wrong_results_containers_without_side_effects(self):
        cases = (
            ("string", "malformed"),
            ("int", 7),
            ("list", ["malformed"]),
            ("null", None),
            ("false", False),
            ("zero", 0),
            ("empty_string", ""),
            ("empty_list", []),
            ("role_string", {"code-reviewer": "malformed"}),
            ("role_null", {"code-reviewer": None}),
            ("role_unverified_items_string", {
                "code-reviewer": {"verdict": "pass", "unverified_items": "x"},
            }),
            ("role_findings_dict", {
                "code-reviewer": {"verdict": "fail", "findings": {"x": 1}},
            }),
        )
        for label, bad in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                ctx = self._base_ctx(verification_results=bad)
                out, event = self._call_gating(tmp, ctx)
                self.assertEqual(out["state"], "BLOCKED", out)
                self.assertEqual(event["reason"], MALFORMED_EVIDENCE_PREFIX)
                self.assertEqual(out["context"]["verification_results"], bad)
                self.assertTrue(any(
                    "verification_results" in error
                    for error in out["context"]["checkpoint_evidence_errors"]
                ), out["context"]["checkpoint_evidence_errors"])
                self.assertNotIn("gate_summary", out["context"])

    def test_gating_rejects_non_mapping_profiles_before_gate_work(self):
        for bad in (7, "profile", [], False, None):
            with self.subTest(profile=bad), tempfile.TemporaryDirectory() as tmp:
                ctx = self._base_ctx(verification_repo_profile=bad)
                self.assertTrue(any("verification_repo_profile" in item for item in checkpoint_evidence_errors(ctx)))
                out, event = self._call_gating(tmp, ctx)
                self.assertEqual((out["state"], event["reason"]), ("BLOCKED", MALFORMED_EVIDENCE_PREFIX))
                self.assertEqual(out["context"]["verification_repo_profile"], bad)

    def test_gating_does_not_certify_incomplete_task_command_evidence(self):
        ok = {"command": "true", "exit_code": 0, "timed_out": False}
        unit = dict(ok, command="python3 -m unittest")
        skipped = {"status": "ok", "result": {"format": "unittest", "exit_code": 0,
                    "test_status": "passed", "tests": 1, "counts": {"skipped": 1}}}
        for required, results in (
            (["false"], []), (["false"], [ok]), (["true", "true"], [ok]),
            (["true"], [dict(ok, exit_code=False)]), (["true"], [dict(ok, exit_code=1)]),
            (["true"], [dict(ok, timed_out=True)]), (["true"], [ok, dict(ok, exit_code=2)]),
            ([unit["command"]], [unit]), ([unit["command"]], [dict(unit, test_log=skipped)]),
        ):
            with self.subTest(required=required, results=results), tempfile.TemporaryDirectory() as tmp:
                saved = {
                    "base_sha": "b" * 40, "candidate_sha": "c" * 40, "fingerprint": "fp",
                    "snapshot_version": state_machine.integrations.POLICY_SNAPSHOT_VERSION,
                    "results": results, "failures": [], "invariant_results": [], "warnings": [],
                }
                ctx = self._base_ctx(verification_preflight=saved)
                ctx["task_snapshot"]["verification"] = required
                out, event = self._call_gating(tmp, ctx)
                self.assertEqual((out["state"], event["reason"]), ("BLOCKED", MALFORMED_EVIDENCE_PREFIX))
                self.assertEqual(out["context"]["verification_preflight"], saved)
                self.assertNotIn("gate_summary", out["context"])

    def test_gating_blocks_wrong_preflight_containers_without_side_effects(self):
        good_preflight = {
            "base_sha": "b" * 40, "candidate_sha": "c" * 40, "fingerprint": "fp",
            "results": [], "failures": [], "invariant_results": [], "warnings": [],
            "invariant_rules": [], "missing_ledger": "warn",
        }
        bad_preflights = (
            ("string", "malformed"),
            ("int", 7),
            ("list", ["malformed"]),
            ("null", None),
            ("false", False),
            ("zero", 0),
            ("empty_string", ""),
            ("empty_list", []),
            ("empty_dict", {}),
            ("missing_results", {
                k: v for k, v in good_preflight.items() if k != "results"
            }),
            ("results_string", {**good_preflight, "results": "malformed"}),
            ("results_item_string", {**good_preflight, "results": ["malformed"]}),
            ("failures_dict", {**good_preflight, "failures": {"x": 1}}),
            ("failures_item_null", {**good_preflight, "failures": [None]}),
            ("invariant_results_string", {**good_preflight, "invariant_results": "no"}),
            ("warnings_string", {**good_preflight, "warnings": "no"}),
            ("candidate_sha_int", {**good_preflight, "candidate_sha": 7}),
            ("base_sha_missing", {
                k: v for k, v in good_preflight.items() if k != "base_sha"
            }),
            ("fingerprint_missing", {
                k: v for k, v in good_preflight.items() if k != "fingerprint"
            }),
            ("fingerprint_dict", {**good_preflight, "fingerprint": {}}),
            ("invariant_rules_string", {**good_preflight, "invariant_rules": "no"}),
            ("missing_ledger_int", {**good_preflight, "missing_ledger": 1}),
        )
        for label, bad in bad_preflights:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                ctx = self._base_ctx(verification_preflight=bad)
                out, event = self._call_gating(tmp, ctx)
                self.assertEqual(out["state"], "BLOCKED", out)
                self.assertEqual(event["reason"], MALFORMED_EVIDENCE_PREFIX)
                self.assertEqual(out["context"]["verification_preflight"], bad)
                self.assertTrue(any(
                    "verification_preflight" in error
                    for error in out["context"]["checkpoint_evidence_errors"]
                ), out["context"]["checkpoint_evidence_errors"])
                self.assertNotIn("gate_summary", out["context"])

        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._base_ctx(verification_preflight=good_preflight)
            config, conn, run = self._setup_gating(tmp, ctx, max_retries=0)
            try:
                status = (0, {"status": "ok", "result": {
                    "head": "c" * 40, "dirty": False, "changes": [],
                }}, "")
                with mock.patch.object(
                    state_machine.integrations, "repo_status", return_value=status,
                ), mock.patch.object(
                    state_machine, "_policy_snapshot", return_value="fp",
                ), mock.patch.object(
                    state_machine, "_policy_paths", return_value=[],
                ), mock.patch.object(
                    state_machine.integrations, "run_verification_command",
                    side_effect=AssertionError("valid preflight must be reused"),
                ), mock.patch.object(
                    state_machine, "run_cli",
                    side_effect=AssertionError("model must not run"),
                ):
                    out = state_machine._handle_gating(
                        conn, config, run, now_fn=lambda: 200,
                    )
                self.assertEqual(out["state"], "DONE", out)
                self.assertTrue(out["context"]["gate_summary"]["passed"])
            finally:
                conn.close()

    def test_gating_blocks_malformed_specs_without_side_effects(self):
        for label, bad in (
            ("string", "malformed"),
            ("list_item", ["malformed"]),
            ("missing_role", [{"required": True}]),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                ctx = self._base_ctx(verification_specs=bad)
                out, event = self._call_gating(tmp, ctx)
                self.assertEqual(out["state"], "BLOCKED", out)
                self.assertEqual(event["reason"], MALFORMED_EVIDENCE_PREFIX)
                self.assertEqual(out["context"]["verification_specs"], bad)
                self.assertTrue(any(
                    "verification_specs" in error
                    for error in out["context"]["checkpoint_evidence_errors"]
                ), out["context"]["checkpoint_evidence_errors"])

    def test_gating_absent_optional_evidence_and_empty_results_remain_valid(self):
        self.assertEqual(checkpoint_evidence_errors({}), [])
        self.assertEqual(checkpoint_evidence_errors({
            "verification_results": {},
        }), [])
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._base_ctx()
            config, conn, run = self._setup_gating(tmp, ctx, max_retries=0)
            try:
                status = (0, {"status": "ok", "result": {
                    "head": "c" * 40, "dirty": False, "changes": [],
                }}, "")
                with mock.patch.object(
                    state_machine.integrations, "repo_status", return_value=status,
                ), mock.patch.object(
                    state_machine, "_policy_paths", return_value=[],
                ), mock.patch.object(
                    state_machine, "_policy_snapshot", return_value="stable-branch",
                ), mock.patch.object(
                    state_machine, "run_cli",
                    side_effect=AssertionError("model must not run"),
                ):
                    out = state_machine._handle_gating(
                        conn, config, run, now_fn=lambda: 200,
                    )
                self.assertEqual(out["state"], "DONE", out)
            finally:
                conn.close()

    def test_gating_empty_results_still_reports_missing_required_verifier(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = self._base_ctx(
                verification_results={},
                verification_specs=[{
                    "role": "code-reviewer", "required": True, "strategy": "standard",
                }],
            )
            config, conn, run = self._setup_gating(tmp, ctx, max_retries=0)
            try:
                status = (0, {"status": "ok", "result": {
                    "head": "c" * 40, "dirty": False, "changes": [],
                }}, "")
                with mock.patch.object(
                    state_machine.integrations, "repo_status", return_value=status,
                ), mock.patch.object(
                    state_machine, "_policy_paths", return_value=[],
                ), mock.patch.object(
                    state_machine, "run_cli",
                    side_effect=AssertionError("model must not run"),
                ):
                    out = state_machine._handle_gating(
                        conn, config, run, now_fn=lambda: 200,
                    )
                self.assertEqual(out["state"], "BLOCKED", out)
                summary = out["context"]["gate_summary"]
                self.assertFalse(summary["passed"])
                self.assertTrue(any(
                    failure.get("gate") == "verifying"
                    and failure.get("role") == "code-reviewer"
                    and failure.get("verdict") == "missing"
                    for failure in summary["failures"]
                ), summary["failures"])
            finally:
                conn.close()


class DeepReviewMalformedReasonBoundaryTests(IsolatedRunnerTestCase):
    def _run_deep(self, ctx):
        with tempfile.TemporaryDirectory() as tmp:
            config = RunnerConfig(state_dir=Path(tmp), db_path=Path(tmp) / "db.sqlite3")
            run = {
                "run_id": "r1", "task_id": "BRANCH-REVIEW",
                "repo_root": tmp, "base_sha": "b" * 40, "current_sha": "c" * 40,
            }

            def forbidden(*args, **kwargs):
                raise AssertionError("model/candidate must not run")

            records, status, _ = _run_code_review_deep(
                None, config, run, ctx, {"role": "code-reviewer"},
                pick_candidate_fn=forbidden, next_attempt_fn=forbidden, now_fn=lambda: 0,
            )
            self.assertEqual((records, status), ([], "done"))
            return ctx["verification_results"]["code-reviewer"]

    def _ctx(self, acceptance=None, **task_extra):
        task = {
            "task_id": "BRANCH-REVIEW", "goal": "verify",
            "acceptance": ["check the diff"] if acceptance is None else acceptance,
        }
        task.update(task_extra)
        return {
            "merge_candidate": {"base_sha": "b" * 40, "candidate_sha": "c" * 40},
            "task_snapshot": task,
        }

    def test_acceptance_only_keeps_existing_reason_and_recovery(self):
        cases = (
            ("missing", {}),
            ("string", {"acceptance": "check the diff"}),
            ("empty", {"acceptance": []}),
        )
        for label, task in cases:
            with self.subTest(case=label):
                ctx = {"merge_candidate": {
                    "base_sha": "b" * 40, "candidate_sha": "c" * 40,
                }, "task_snapshot": {"task_id": "BRANCH-REVIEW", **task}}
                entry = self._run_deep(ctx)
                self.assertEqual(entry["incomplete_reason"], MALFORMED_ACCEPTANCE_PREFIX)
                self.assertEqual(
                    entry["next_action"],
                    "repair the stored merge checkpoint acceptance and re-run review",
                )
                self.assertTrue(any(
                    item.startswith("BLOCKER: malformed_merge_checkpoint_acceptance")
                    for item in entry["findings"]
                ), entry["findings"])

    def test_verification_only_reports_verification_reason_and_field(self):
        cases = (
            ("string", "bad"),
            ("none", None),
            ("false", False),
            ("empty_string", ""),
            ("dict", {}),
            ("truthy_dict", {"false": True}),
            ("bad_item", ["true", None]),
            ("int_item", [1]),
        )
        for label, bad in cases:
            with self.subTest(case=label):
                ctx = self._ctx(verification=bad)
                ctx["verifier_substeps"] = {"code-reviewer": {"finders": {
                    "finder1": {
                        "verdict": "fail", "checked_sha": "c" * 40,
                        "findings": ["BLOCKER: preserved finder defect"],
                        "evidence": ["ev"], "unverified_items": ["resumed"],
                    },
                }}}
                entry = self._run_deep(ctx)
                self.assertEqual(entry["incomplete_reason"], MALFORMED_VERIFICATION_PREFIX)
                self.assertTrue(
                    entry["next_action"].startswith("repair the stored task_snapshot.verification"),
                    entry["next_action"],
                )
                self.assertNotIn("acceptance", entry["next_action"])
                self.assertTrue(any(
                    item.startswith("BLOCKER: malformed_verification")
                    for item in entry["findings"]
                ), entry["findings"])
                self.assertTrue(any(
                    item.startswith("malformed_verification")
                    for item in entry["unverified_items"]
                ), entry["unverified_items"])
                self.assertIn("BLOCKER: preserved finder defect", entry["findings"])
                self.assertEqual(ctx["task_snapshot"]["verification"], bad)

    def test_simultaneous_acceptance_and_verification_issues_are_both_reported(self):
        ctx = self._ctx(acceptance="check the diff", verification="bad")
        entry = self._run_deep(ctx)
        self.assertEqual(entry["incomplete_reason"], MALFORMED_ACCEPTANCE_PREFIX)
        self.assertIn("acceptance", entry["next_action"])
        self.assertIn("verification", entry["next_action"])
        joined = " ".join(entry["findings"])
        self.assertIn(MALFORMED_ACCEPTANCE_PREFIX, joined)
        self.assertIn(MALFORMED_VERIFICATION_PREFIX, joined)

    def test_valid_optional_verification_does_not_use_malformed_reason(self):
        for label, extra in (
            ("omitted", {}),
            ("empty", {"verification": []}),
            ("commands", {"verification": ["echo ok"]}),
        ):
            with self.subTest(case=label):
                ctx = self._ctx(**extra)
                entry = self._run_deep(ctx)
                self.assertNotEqual(entry.get("incomplete_reason"), MALFORMED_VERIFICATION_PREFIX)
                self.assertNotEqual(
                    entry.get("incomplete_reason"), MALFORMED_ACCEPTANCE_PREFIX,
                )
                self.assertFalse(any(
                    "malformed_verification" in item
                    or "malformed_merge_checkpoint_acceptance" in item
                    for item in entry["findings"]
                ), entry["findings"])


if __name__ == "__main__":
    unittest.main()
