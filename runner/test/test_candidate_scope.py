"""Regression tests for candidate-only merge review scope (split A1).

Covers: certain current-PR downstream separation, preservation for other /
ambiguous PRs and real status-posting defects, original-task immutability,
and structured blocking of malformed checkpoint acceptance.
"""

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

from runner_test_case import IsolatedRunnerTestCase

from omb_runner import state_machine, store, verifiers
from omb_runner.adapters.base import CliResult
from omb_runner.config import RunnerConfig
from omb_runner.repo_profile import clean_git_env
from omb_runner.review_scope import (
    BRANCH_REVIEW_AGGREGATE_ACCEPTANCE,
    BRANCH_REVIEW_TASK_ID,
    MALFORMED_LEASE_PREFIX,
    MALFORMED_VERIFICATION_PREFIX,
    VERIFIER_SCOPE_ACCEPTANCE,
    MalformedCheckpointError,
    acceptance_errors,
    candidate_task,
    checkpoint_acceptance_errors,
    checkpoint_lease_errors,
    checkpoint_verification_errors,
    current_pr_number,
    is_pure_downstream_outcome,
    lease_errors,
    lease_lists,
    verification_errors,
    verifier_task,
)
from omb_runner.verifiers.code_review import _run_code_review_deep
from omb_runner.verifiers.merge_findings import MERGE_FINDINGS_VERSION


_SELECTOR_ENV_KEYS = (
    "OMB_DEFAULT_CATALOG",
    "OMB_MODEL_SELECTOR_ROOT",
    "OMB_DEFAULT_READINESS",
    "OMB_DEFAULT_SELECTOR_STATE",
)


@contextmanager
def _isolated_selector_paths():
    """Hide ambient selector-path overrides only for this module's test run."""
    saved = {key: os.environ[key] for key in _SELECTOR_ENV_KEYS if key in os.environ}
    for key in saved:
        os.environ.pop(key, None)
    try:
        yield
    finally:
        for key in _SELECTOR_ENV_KEYS:
            os.environ.pop(key, None)
        os.environ.update(saved)


class CandidateScopeTestCase(IsolatedRunnerTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.enterClassContext(_isolated_selector_paths())

    def run(self, result=None):
        with _isolated_selector_paths():
            return super().run(result)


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


class AcceptanceValidationTests(CandidateScopeTestCase):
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


MALFORMED_VERIFICATION_VALUES = (
    ("truthy_dict", {"false": True}),
    ("non_list_string", "true"),
    ("int", 7),
    ("null", None),
    ("false", False),
    ("zero", 0),
    ("empty_string", ""),
    ("empty_dict", {}),
    ("null_item", ["true", None]),
    ("blank_item", ["  "]),
    ("empty_item", [""]),
    ("int_item", [1]),
    ("dict_item", [{"command": "true"}]),
    ("nul_item", ["a\0b"]),
)


class VerificationValidationTests(CandidateScopeTestCase):
    def test_optional_omission_empty_list_and_valid_commands_stay_valid(self):
        self.assertEqual(verification_errors({}), [])
        self.assertEqual(verification_errors({"verification": []}), [])
        self.assertEqual(verification_errors({"verification": ["echo ok", "true"]}), [])
        self.assertEqual(acceptance_errors({"acceptance": ["ok"]}), [])
        self.assertEqual(acceptance_errors({"acceptance": ["ok"], "verification": []}), [])
        self.assertEqual(
            acceptance_errors({"acceptance": ["ok"], "verification": ["echo ok"]}), []
        )
        for verification in (None, [], ["echo ok"]):
            ctx = branch_ctx(["check the diff"])
            if verification is not None:
                ctx["task_snapshot"]["verification"] = verification
            self.assertEqual(checkpoint_acceptance_errors(ctx), [])
            self.assertEqual(checkpoint_verification_errors(ctx), [])
            projected = verifier_task(ctx)
            self.assertEqual(projected["acceptance"][0], "check the diff")
            if verification is None:
                self.assertNotIn("verification", projected)
            else:
                self.assertEqual(projected["verification"], verification)

    def test_malformed_verification_is_structured_error_for_acceptance_and_scope(self):
        self.assertTrue(verification_errors({"verification": ("true",)}))
        for label, bad in MALFORMED_VERIFICATION_VALUES:
            with self.subTest(case=label):
                errors = verification_errors({"verification": bad})
                self.assertTrue(errors)
                self.assertTrue(all(
                    error.startswith(f"{MALFORMED_VERIFICATION_PREFIX}:")
                    for error in errors
                ), errors)
                task = {"acceptance": ["ok"], "verification": bad}
                self.assertTrue(any(
                    error.startswith(f"{MALFORMED_VERIFICATION_PREFIX}:")
                    for error in acceptance_errors(task)
                ))
                ctx = branch_ctx(["check the diff"])
                ctx["task_snapshot"]["verification"] = bad
                self.assertTrue(checkpoint_verification_errors(ctx))
                self.assertTrue(checkpoint_acceptance_errors(ctx))
                with self.assertRaises(MalformedCheckpointError):
                    verifier_task(ctx)
                projected, scope_errors = candidate_task(ctx)
                self.assertIsNone(projected)
                self.assertTrue(any(
                    error.startswith(f"{MALFORMED_VERIFICATION_PREFIX}:")
                    for error in scope_errors
                ), scope_errors)

    def test_direct_preflight_rejects_malformed_verification_without_downstream_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = RunnerConfig(state_dir=Path(tmp), db_path=Path(tmp) / "db.sqlite3")
            conn = store.connect(config.db_path)
            try:
                for index, (label, bad) in enumerate(MALFORMED_VERIFICATION_VALUES):
                    with self.subTest(case=label):
                        run_id = f"preflight-malformed-{index}"
                        ctx = {"task_snapshot": {
                            "task_id": "T", "write_paths": [], "verification": bad,
                        }}
                        store.create_run(
                            conn, run_id=run_id, plan_id="p1", task_id="T",
                            repo_root=tmp, base_sha="b" * 40, authorized=True,
                            context=ctx, now=100,
                        )
                        run = None
                        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
                            run = store.commit_step(
                                conn, run_id, next_state=state, reason="setup",
                                context=dict(run["context"]) if run else ctx,
                                current_sha="c" * 40, now=101,
                            )
                        with mock.patch.object(
                            state_machine.integrations, "repo_status",
                            side_effect=AssertionError("repo_status must not run"),
                        ), mock.patch.object(
                            state_machine.integrations, "run_verification_command",
                            side_effect=AssertionError("command must not run"),
                        ), mock.patch.object(
                            state_machine, "run_cli",
                            side_effect=AssertionError("model must not run"),
                        ):
                            out = state_machine._verification_preflight(
                                conn, config, run, dict(run["context"]), lambda: 200,
                            )
                        self.assertEqual(out["state"], "BLOCKED", out)
                        self.assertEqual(
                            store.list_transition_events(conn, run_id)[-1]["reason"],
                            MALFORMED_VERIFICATION_PREFIX,
                        )
                        self.assertIn(
                            MALFORMED_VERIFICATION_PREFIX,
                            out["context"]["verification_plan_error"],
                        )
            finally:
                conn.close()

    def test_direct_preflight_positive_controls_preserve_optional_and_valid_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = RunnerConfig(state_dir=Path(tmp), db_path=Path(tmp) / "db.sqlite3")
            conn = store.connect(config.db_path)
            try:
                for index, (label, verification) in enumerate((
                    ("omitted", None),
                    ("empty", []),
                )):
                    with self.subTest(case=label):
                        run_id = f"preflight-valid-{index}"
                        ctx = {"task_snapshot": {"task_id": "T", "write_paths": []}}
                        if verification is not None:
                            ctx["task_snapshot"]["verification"] = verification
                        store.create_run(
                            conn, run_id=run_id, plan_id="p1", task_id="T",
                            repo_root=tmp, base_sha="b" * 40, authorized=True,
                            context=ctx, now=100,
                        )
                        run = None
                        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
                            run = store.commit_step(
                                conn, run_id, next_state=state, reason="setup",
                                context=dict(run["context"]) if run else ctx,
                                current_sha="c" * 40, now=101,
                            )
                        with mock.patch.object(
                            state_machine.integrations, "repo_status",
                            side_effect=AssertionError("repo_status must not run"),
                        ), mock.patch.object(
                            state_machine.integrations, "run_verification_command",
                            side_effect=AssertionError("command must not run"),
                        ):
                            out = state_machine._verification_preflight(
                                conn, config, run, dict(run["context"]), lambda: 200,
                            )
                        self.assertIsNone(out)

                run_id = "preflight-valid-commands"
                ctx = {"task_snapshot": {
                    "task_id": "T", "write_paths": [], "verification": ["echo ok"],
                }}
                store.create_run(
                    conn, run_id=run_id, plan_id="p1", task_id="T",
                    repo_root=tmp, base_sha="b" * 40, authorized=True,
                    context=ctx, now=100,
                )
                run = None
                for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
                    run = store.commit_step(
                        conn, run_id, next_state=state, reason="setup",
                        context=dict(run["context"]) if run else ctx,
                        current_sha="c" * 40, now=101,
                    )
                status = (0, {"status": "ok", "result": {
                    "head": "c" * 40, "dirty": False, "changes": [],
                }}, "")
                with mock.patch.object(
                    state_machine.integrations, "repo_status", return_value=status,
                ), mock.patch.object(
                    state_machine, "_policy_snapshot", return_value="fp",
                ), mock.patch.object(
                    state_machine.integrations, "run_verification_command",
                    return_value=(0, False),
                ) as run_command:
                    out = state_machine._verification_preflight(
                        conn, config, run, dict(run["context"]), lambda: 200,
                    )
                self.assertEqual(out["state"], "VERIFYING", out)
                self.assertEqual(
                    store.list_transition_events(conn, run_id)[-1]["reason"],
                    "policy_preflight_passed",
                )
                run_command.assert_called_once()
                self.assertEqual(run_command.call_args.args[0], "echo ok")
            finally:
                conn.close()

    def test_restored_checkpoint_guard_blocks_malformed_verification_before_work(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = RunnerConfig(state_dir=Path(tmp), db_path=Path(tmp) / "db.sqlite3")
            conn = store.connect(config.db_path)
            try:
                for state, handler in (
                    ("VERIFYING", state_machine._handle_verifying),
                    ("GATING", state_machine._handle_gating),
                ):
                    for index, (label, bad) in enumerate(MALFORMED_VERIFICATION_VALUES):
                        with self.subTest(state=state, case=label):
                            run_id = f"{state.lower()}-malformed-{index}"
                            ctx = {"task_snapshot": {
                                "task_id": "T", "write_paths": [], "verification": bad,
                            }}
                            store.create_run(
                                conn, run_id=run_id, plan_id="p1", task_id="T",
                                repo_root=tmp, base_sha="b" * 40, authorized=True,
                                max_retries=0, context=ctx, now=100,
                            )
                            states = ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", state)
                            run = None
                            for next_state in states:
                                run = store.commit_step(
                                    conn, run_id, next_state=next_state, reason="setup",
                                    context=dict(run["context"]) if run else ctx,
                                    current_sha="c" * 40, now=101,
                                )
                            with mock.patch.object(
                                state_machine.integrations, "repo_status",
                                side_effect=AssertionError("repo_status must not run"),
                            ), mock.patch.object(
                                state_machine.integrations, "run_verification_command",
                                side_effect=AssertionError("command must not run"),
                            ), mock.patch.object(
                                state_machine, "_verification_preflight",
                                side_effect=AssertionError("preflight must not run"),
                            ), mock.patch.object(
                                state_machine, "run_cli",
                                side_effect=AssertionError("model must not run"),
                            ), mock.patch.object(
                                state_machine, "_pick_verifier_candidate",
                                side_effect=AssertionError("candidate must not run"),
                            ):
                                out = handler(conn, config, run, now_fn=lambda: 200)
                            self.assertEqual(out["state"], "BLOCKED", out)
                            self.assertEqual(
                                store.list_transition_events(conn, run_id)[-1]["reason"],
                                MALFORMED_VERIFICATION_PREFIX,
                            )
                            self.assertNotIn("gate_summary", out["context"])
            finally:
                conn.close()

    def test_gating_fallback_rejects_malformed_verification_without_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = RunnerConfig(state_dir=Path(tmp), db_path=Path(tmp) / "db.sqlite3")
            conn = store.connect(config.db_path)
            try:
                for index, (label, bad) in enumerate((
                    ("truthy_dict", {"false": True}),
                    ("null", None),
                    ("malformed_item", ["true", None]),
                )):
                    with self.subTest(case=label):
                        run_id = f"gate-fallback-{index}"
                        ctx = {"task_snapshot": {
                            "task_id": "T", "write_paths": [], "verification": bad,
                        }}
                        store.create_run(
                            conn, run_id=run_id, plan_id="p1", task_id="T",
                            repo_root=tmp, base_sha="b" * 40, authorized=True,
                            max_retries=0, context=ctx, now=100,
                        )
                        run = None
                        for next_state in (
                            "PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING",
                        ):
                            run = store.commit_step(
                                conn, run_id, next_state=next_state, reason="setup",
                                context=dict(run["context"]) if run else ctx,
                                current_sha="c" * 40, now=101,
                            )
                        with mock.patch.object(
                            state_machine, "_block_malformed_checkpoint", return_value=None,
                        ), mock.patch.object(
                            state_machine.integrations, "repo_status", return_value=(
                                0, {"status": "ok", "result": {
                                    "head": "c" * 40, "dirty": False, "changes": [],
                                }}, "",
                            ),
                        ), mock.patch.object(
                            state_machine, "_policy_paths", return_value=[],
                        ), mock.patch.object(
                            state_machine.integrations, "run_verification_command",
                            side_effect=AssertionError("command must not run"),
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
                            failure.get("gate") == "verification"
                            and failure.get("reason") == MALFORMED_VERIFICATION_PREFIX
                            for failure in summary["failures"]
                        ), summary["failures"])
                        self.assertEqual(summary["checks"]["verification"], [])
                        self.assertTrue(summary["checks"]["verification_errors"])
            finally:
                conn.close()

    def test_executing_omitted_and_empty_verification_dispatch_without_crash(self):
        cand = {
            "id": "local-test", "executor": "codex", "model": "test-model",
            "effort": "high", "environment": "local", "quota_group": "test-group",
        }
        for label, explicit_empty in (("omitted", False), ("explicit_empty", True)):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                config = RunnerConfig(
                    state_dir=Path(tmp) / "state", db_path=Path(tmp) / "db.sqlite3",
                )
                conn = store.connect(config.db_path)
                try:
                    task = {
                        "task_id": "T", "goal": "Fix add", "acceptance": ["ok"],
                        "write_paths": [], "resources": [],
                    }
                    if explicit_empty:
                        task["verification"] = []
                    ctx = {
                        "task_snapshot": task,
                        "selector_input": {
                            "task_id": "T", "goal": "Fix add", "acceptance": ["ok"],
                            "required_tools": ["repository", "shell"],
                        },
                        "candidates": [cand],
                        "active_candidate_idx": 0,
                        "blocked_quota_groups": [],
                        "disabled_profiles": [],
                        "quota_resets": [],
                        "resume_sessions": {},
                        "catalog_path": str(Path(tmp) / "catalog.json"),
                    }
                    store.create_run(
                        conn, run_id="run-verification", plan_id="p1", task_id="T",
                        repo_root=tmp, base_sha="b" * 40, authorized=True,
                        context=ctx, now=100,
                    )
                    run = None
                    for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
                        run = store.commit_step(
                            conn, "run-verification", next_state=state, reason="setup",
                            context=dict(run["context"]) if run else ctx,
                            current_sha="c" * 40, now=101,
                        )
                    requests = []

                    def _dispatch(req, cfg):
                        requests.append(req)
                        return CliResult(
                            status="ok", exit_code=0, session_id=None,
                            structured_output={
                                "status": "completed", "changed_files": [],
                                "commit_sha": None, "test_summary": "ok",
                                "remaining_issues": [], "question": None,
                            },
                            stdout_log_path="", stderr_log_path="",
                            error_detail=None, retry_after_sec=None,
                        )

                    with mock.patch.object(
                        state_machine.integrations, "check_candidates",
                        return_value=(0, {"candidates": [cand]}, ""),
                    ), mock.patch.object(
                        state_machine.integrations, "repo_status",
                        return_value=(0, {"status": "ok", "result": {
                            "head": "c" * 40, "dirty": False, "changes": [],
                        }}, ""),
                    ), mock.patch.object(
                        state_machine, "run_cli", side_effect=_dispatch,
                    ):
                        out = state_machine._handle_executing(
                            conn, config, run, now_fn=lambda: 300,
                        )
                    self.assertEqual(out["state"], "GATING", out)
                    self.assertEqual(len(requests), 1)
                    self.assertIn("검증 명령(verification): []", requests[0].prompt)
                    packet = config.state_dir / "runs" / "run-verification" / "dispatch-candidates.json"
                    self.assertEqual(
                        json.loads(packet.read_text(encoding="utf-8"))["task"]["verification"], [],
                    )
                    self.assertEqual(
                        store.load_run(conn, "run-verification")["context"]["task_snapshot"],
                        task,
                    )
                finally:
                    conn.close()

    def test_executing_rejects_malformed_present_verification_before_dispatch(self):
        cand = {
            "id": "local-test", "executor": "codex", "model": "test-model",
            "effort": "high", "environment": "local", "quota_group": "test-group",
        }
        malformed = (
            ("null", None),
            ("false", False),
            ("zero", 0),
            ("empty_string", ""),
            ("empty_dict", {}),
            ("non_list_string", "echo ok"),
            ("int", 7),
            ("truthy_dict", {"echo ok": True}),
            ("null_item", ["echo ok", None]),
            ("blank_item", ["  "]),
            ("int_item", [1]),
            ("nul_item", ["echo\0ok"]),
        )
        for index, (label, bad) in enumerate(malformed):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                config = RunnerConfig(
                    state_dir=Path(tmp) / "state", db_path=Path(tmp) / "db.sqlite3",
                )
                conn = store.connect(config.db_path)
                try:
                    ctx = {
                        "task_snapshot": {
                            "task_id": "T", "goal": "Fix add", "acceptance": ["ok"],
                            "write_paths": [], "resources": [],
                            "verification": bad,
                        },
                        "selector_input": {
                            "task_id": "T", "goal": "Fix add", "acceptance": ["ok"],
                            "required_tools": ["repository", "shell"],
                        },
                        "candidates": [cand],
                        "active_candidate_idx": 0,
                        "blocked_quota_groups": [],
                        "disabled_profiles": [],
                        "quota_resets": [],
                        "resume_sessions": {},
                        "catalog_path": str(Path(tmp) / "catalog.json"),
                    }
                    run_id = f"run-bad-verification-{index}"
                    store.create_run(
                        conn, run_id=run_id, plan_id="p1", task_id="T",
                        repo_root=tmp, base_sha="b" * 40, authorized=True,
                        context=ctx, now=100,
                    )
                    run = None
                    for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
                        run = store.commit_step(
                            conn, run_id, next_state=state, reason="setup",
                            context=dict(run["context"]) if run else ctx,
                            current_sha="c" * 40, now=101,
                        )
                    with mock.patch.object(
                        state_machine.integrations, "check_candidates",
                        side_effect=AssertionError("malformed checkpoint must not dispatch"),
                    ), mock.patch.object(
                        state_machine.integrations, "repo_status",
                        side_effect=AssertionError("repo status must not run"),
                    ), mock.patch.object(
                        state_machine, "run_cli",
                        side_effect=AssertionError("model must not run"),
                    ):
                        out = state_machine._handle_executing(
                            conn, config, run, now_fn=lambda: 200,
                        )
                    self.assertEqual(out["state"], "BLOCKED", out)
                    self.assertEqual(
                        store.list_transition_events(conn, run_id)[-1]["reason"],
                        MALFORMED_VERIFICATION_PREFIX,
                    )
                finally:
                    conn.close()


class CurrentPrIdentityTests(CandidateScopeTestCase):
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

    def test_multi_pr_zero_and_unicode_ids_are_ambiguous_or_ignored(self):
        for task_id in ("pr-38-vs-pr-99", "pr-38-pr-99"):
            ctx = branch_ctx([])
            ctx["task_snapshot"]["task_id"] = task_id
            with self.subTest(task_id=task_id):
                self.assertIsNone(current_pr_number(ctx))
        ctx = branch_ctx([])
        ctx["task_snapshot"]["task_id"] = "pr-0-work"
        self.assertIsNone(current_pr_number(ctx))
        ctx = deliver_ctx([])
        ctx["run_id"] = "run-pr-0"
        self.assertEqual(current_pr_number(ctx), 38)
        ctx = deliver_ctx([])
        ctx["deliver_pr"] = "²"
        self.assertEqual(current_pr_number(ctx), 38)
        ctx = branch_ctx([])
        ctx["deliver_pr"] = "²"
        self.assertIsNone(current_pr_number(ctx))


class ProjectionTests(CandidateScopeTestCase):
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
        self.assertIn("PR 병합이 완료되지 않았습니다", projected["acceptance"])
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
    def test_ko_genuine_verification_obligations_preserved(self):
        # Bare PR/상태/병합 without their paired merge/publication predicate
        # are real verification obligations, not downstream outcomes.
        instructions = [
            "PR #38을 확인하라", "PR을 확인하라", "PR #38 확인",
            "PR #38 완료 여부를 확인하라", "상태를 확인하라", "병합을 확인하라",
        ]
        for text in instructions:
            with self.subTest(text=text, case="instruction_preserved"):
                self.assertFalse(is_pure_downstream_outcome(text, instruction=True))
                projected = verifier_task(deliver_ctx([text, "check the diff"]))
                self.assertIn(text, projected["acceptance"])
        failures = [
            "PR #38이 검증되지 않았습니다", "PR #38을 확인하지 못했습니다",
            "PR #38 미검증", "상태가 확인되지 않았습니다",
        ]
        for text in failures:
            with self.subTest(text=text, case="failure_preserved"):
                self.assertFalse(is_pure_downstream_outcome(text))
                self.assertFalse(is_pure_downstream_outcome(text, instruction=True))
                projected = verifier_task(deliver_ctx([text, "check the diff"]))
                self.assertIn(text, projected["acceptance"])
        for text in ("이번 검수에서 PR을 확인하지 못했습니다", "이번 검수에서 PR 미검증"):
            with self.subTest(text=text, case="self_scoped_failure_preserved"):
                self.assertFalse(is_pure_downstream_outcome(text))
                projected = verifier_task(branch_ctx([text, "check the diff"]))
                self.assertIn(text, projected["acceptance"])
        # Paired forms remain pure: bare PR + merge predicate, bare 상태 +
        # publication predicate.
        for text in ("PR #38이 병합되지 않았습니다", "상태가 게시되지 않았습니다"):
            with self.subTest(text=text, case="paired_pure"):
                self.assertTrue(is_pure_downstream_outcome(text))

    def test_en_self_scoped_affirmative_and_has_forms(self):
        for text in (
            "PR has not been merged in this run",
            "merge status was not published in the current review",
            "PR #38 merge has not been verified",
            "PR #38 merge has not been completed",
        ):
            with self.subTest(text=text, case="pure_statement"):
                self.assertTrue(is_pure_downstream_outcome(text))
        # Self-scoped unnumbered English outcomes separate when PR unknown.
        projected = verifier_task(branch_ctx(
            ["PR has not been merged in this run", "check the diff"]))
        self.assertEqual(projected["acceptance"], ["check the diff", VERIFIER_SCOPE_ACCEPTANCE])
        for text in (
            "Verify that PR #38 has been merged",
            "Confirm whether merge status was published",
            "Ensure omb-runner/merge status is posted",
        ):
            with self.subTest(text=text, case="pure_instruction"):
                self.assertTrue(is_pure_downstream_outcome(text, instruction=True))
                self.assertFalse(is_pure_downstream_outcome(text))
        self.assertTrue(is_pure_downstream_outcome(
            "Could not verify whether PR #38 was merged"))

    def test_scope_filters_only_the_current_delivery_outcome(self):
        # #38 obligation 58, reproduced within this PR's reachable scope.
        for text, downstream in (
            ("Verify omb-runner/merge status payload serialization.", False),
            ("Confirm that PR #38 has been merged.", True),
            ("Confirm that PR #39 has been merged.", False),
            ("Confirm that PR #38 was merged and verify payload serialization.", False),
            ("Confirm that PR #38 was verified.", False),
            ("이번 실행에서 PR #38 병합 완료 여부를 확인하지 못합니다.", True),
            ("이번 실행에서 PR #38이 병합되었는지 확인하세요.", True),
        ):
            with self.subTest(text=text):
                ctx = deliver_ctx([text], goal=text)
                scoped = verifier_task(ctx)
                self.assertEqual(scoped["goal"] == text, not downstream)
                self.assertEqual(text in scoped["acceptance"], not downstream)

    def test_branch_review_literals_have_single_owner(self):
        # #38 obligation 61: one definition shared by state_machine.
        self.assertIs(state_machine.BRANCH_REVIEW_TASK_ID, BRANCH_REVIEW_TASK_ID)
        self.assertIs(
            state_machine.BRANCH_REVIEW_AGGREGATE_ACCEPTANCE,
            BRANCH_REVIEW_AGGREGATE_ACCEPTANCE,
        )
        ctx = branch_ctx([BRANCH_REVIEW_AGGREGATE_ACCEPTANCE, "check the diff"])
        scoped = verifier_task(ctx)
        self.assertNotIn(BRANCH_REVIEW_AGGREGATE_ACCEPTANCE, scoped["acceptance"])
        self.assertIn("check the diff", scoped["acceptance"])


class MalformedCheckpointIntegrationTests(CandidateScopeTestCase):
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

    def test_malformed_early_exit_preserves_completed_finder_findings(self):
        ctx = branch_ctx(["check the diff"])
        ctx["task_snapshot"] = {"task_id": "BRANCH-REVIEW"}  # missing acceptance
        ctx["verifier_substeps"] = {
            "code-reviewer": {"finders": {
                "finder1": {
                    "verdict": "fail", "checked_sha": "c" * 40,
                    "findings": ["BLOCKER: resumed finder defect"],
                    "evidence": ["ev"], "unverified_items": ["resumed unverified"],
                },
            }},
        }
        records, status, entry = self._run_deep(ctx)
        self.assertEqual((records, status), ([], "done"))
        self.assertIn("BLOCKER: resumed finder defect", entry["findings"])
        self.assertIn("resumed unverified", entry["unverified_items"])
        # Non-dict substep shapes must not crash the defensive extraction.
        for bad in (None, "nope", {"finders": "nope"}):
            ctx2 = branch_ctx(["check the diff"])
            ctx2["task_snapshot"] = {"task_id": "BRANCH-REVIEW"}
            ctx2["verifier_substeps"] = {"code-reviewer": bad}
            with self.subTest(bad=bad):
                _records, _status, entry2 = self._run_deep(ctx2)
                self.assertEqual(entry2["verdict"], "unverified")

    def test_drive_blocks_malformed_merge_checkpoint_at_gating(self):
        # End-to-end: VERIFYING records the malformed incomplete review,
        # then GATING terminates BLOCKED instead of crashing on
        # task_snapshot dereferences. No model/candidate call is reached.
        for label, mutate in (
            ("missing_task", lambda c: c.pop("task_snapshot")),
            ("string_task", lambda c: c.update(task_snapshot="nope")),
            ("missing_acceptance", lambda c: c.update(
                task_snapshot={"task_id": "BRANCH-REVIEW", "write_paths": []})),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                config = RunnerConfig(state_dir=Path(tmp), db_path=Path(tmp) / "db.sqlite3")
                spec = {
                    "role": "code-reviewer", "strategy": "code-review-deep",
                    "read_only": True, "resources": [], "profile": None, "required": True,
                }
                ctx0 = branch_ctx(["check the diff"])
                ctx0["merge_candidate"] = {
                    "base_sha": "b" * 40, "candidate_sha": "c" * 40,
                    "merge_findings_version": MERGE_FINDINGS_VERSION,
                }
                ctx0["verification_specs"] = [spec]
                ctx0["verification_roles"] = ["code-reviewer"]
                ctx0["verification_results"] = {}
                ctx0["verification_preflight_invalidated"] = True
                mutate(ctx0)
                conn = store.connect(config.db_path)
                try:
                    store.create_run(
                        conn, run_id="run-malformed", plan_id="p1",
                        task_id="BRANCH-REVIEW", repo_root=tmp,
                        base_sha="b" * 40, authorized=True, context=ctx0, now=100,
                    )
                    for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
                        store.commit_step(conn, "run-malformed", next_state=st,
                                          reason="test_setup", context=ctx0, now=101)
                    store.commit_step(
                        conn, "run-malformed", next_state="VERIFYING",
                        reason="test_setup", context=ctx0,
                        current_sha="c" * 40, now=102,
                    )
                    with mock.patch.object(
                        state_machine, "_pick_verifier_candidate",
                        side_effect=AssertionError("model candidate must not run"),
                    ):
                        summary = state_machine.drive(
                            conn, config, "run-malformed", now_fn=lambda: 200)
                finally:
                    conn.close()
                self.assertEqual(summary["state"], "BLOCKED")

    def test_unicode_digit_outcomes_are_not_misclassified(self):
        texts = [
            "PR #９９ has not been merged yet",
            "PR #９９이 병합되지 않았습니다",
            "이번 실행에서 PR #９９ 병합 완료 여부를 확인하라",
            "PR #38９ has not been merged yet",
        ]
        for text in texts:
            with self.subTest(text=text):
                self.assertFalse(is_pure_downstream_outcome(text, instruction=True))
                projected = verifier_task(deliver_ctx([text, "check the diff"]))
                self.assertIn(text, projected["acceptance"])

    def test_multi_pr_structured_id_conflicts_with_deliver_pr(self):
        for task_id in ("pr-38-vs-pr-99", "pr-7-pr-99"):
            with self.subTest(task_id=task_id):
                ctx = deliver_ctx([
                    "All --stage merge tests and verifiers pass for PR #38 against main",
                    "PR #38 has not been merged yet",
                    "check the diff",
                ])
                ctx["task_snapshot"]["task_id"] = task_id
                self.assertIsNone(current_pr_number(ctx))
                projected = verifier_task(ctx)
                self.assertIn(
                    "All --stage merge tests and verifiers pass for PR #38 against main",
                    projected["acceptance"],
                )
                self.assertIn("PR #38 has not been merged yet", projected["acceptance"])

    def test_deliver_aggregate_uses_normalized_current_pr(self):
        ctx = deliver_ctx([
            "All --stage merge tests and verifiers pass for PR #38 against main",
            "check the diff",
        ])
        ctx["deliver_pr"] = " 38 "
        projected = verifier_task(ctx)
        self.assertNotIn(
            "All --stage merge tests and verifiers pass for PR #38 against main",
            projected["acceptance"],
        )
        # Ambiguous structured identity over a raw deliver_pr: preserved.
        ctx2 = deliver_ctx([
            "All --stage merge tests and verifiers pass for PR #38 against main",
            "check the diff",
        ])
        ctx2["task_snapshot"]["task_id"] = "pr-99-work"
        self.assertIn(
            "All --stage merge tests and verifiers pass for PR #38 against main",
            verifier_task(ctx2)["acceptance"],
        )

    def test_huge_digit_pr_values_do_not_raise(self):
        # Overlong digit strings are invalid PR numbers under the single
        # bounded policy: they must be rejected before any int/str conversion
        # that could trip Python's digit limits, never crash formatting.
        huge = "9" * 5000
        ctx = branch_ctx([])
        ctx["deliver_pr"] = huge
        self.assertIsNone(current_pr_number(ctx))
        ctx_int = branch_ctx([])
        ctx_int["deliver_pr"] = 10 ** 5000 - 1
        self.assertIsNone(current_pr_number(ctx_int))
        from omb_runner.review_scope import pr_numbers_in_text
        self.assertEqual(pr_numbers_in_text(f"PR #{huge}"), [])
        # Structured-ID and deliver formatting share the same policy: a
        # huge deliver_pr yields no aggregate match and no ValueError, and
        # candidate_task keeps its documented no-raise contract.
        ctx2 = deliver_ctx([
            "All --stage merge tests and verifiers pass for PR #38 against main",
            f"PR #{huge} has not been merged yet",
            "check the diff",
        ])
        ctx2["deliver_pr"] = huge
        ctx2["task_snapshot"]["task_id"] = "deliver-work"
        projected, errors = candidate_task(ctx2)
        self.assertEqual(errors, [])
        self.assertIn("check the diff", projected["acceptance"])
        self.assertIn(f"PR #{huge} has not been merged yet", projected["acceptance"])

    def test_malformed_early_exit_tolerates_non_dict_plan_and_results(self):
        ctx = branch_ctx(["check the diff"])
        ctx["task_snapshot"] = {"task_id": "BRANCH-REVIEW"}  # missing acceptance
        ctx["verification_plan"] = "nope"
        ctx["verification_results"] = "nope"
        ctx["verifier_substeps"] = {
            "code-reviewer": {"finders": {
                "finder1": {
                    "verdict": "fail", "checked_sha": "c" * 40,
                    "findings": ["BLOCKER: resumed finder defect"],
                    "evidence": ["ev"], "unverified_items": ["resumed unverified"],
                },
            }},
        }
        records, status, entry = self._run_deep(ctx)
        self.assertEqual((records, status), ([], "done"))
        self.assertEqual(entry["verdict"], "unverified")
        self.assertEqual(entry["incomplete_reason"], "malformed_merge_checkpoint_acceptance")
        self.assertIn("BLOCKER: resumed finder defect", entry["findings"])

    def test_preserve_exhausted_tolerates_non_dict_substeps(self):
        from omb_runner.verifiers.code_review import preserve_exhausted_deep_reviews
        with tempfile.TemporaryDirectory() as tmp:
            config = RunnerConfig(state_dir=Path(tmp), db_path=Path(tmp) / "db.sqlite3")
            run = {"run_id": "r1", "task_id": "T", "repo_root": tmp,
                   "base_sha": "b" * 40, "current_sha": "c" * 40}
            spec = {"role": "code-reviewer", "strategy": "code-review-deep"}
            for bad_substeps in (
                "nope", 3, {"code-reviewer": "nope"}, {"code-reviewer": None},
                {"code-reviewer": {"finders": "nope"}},
                {"code-reviewer": {"finders": None}},
            ):
                ctx = {"verifier_substeps": bad_substeps, "verification_results": "nope"}
                with self.subTest(bad=bad_substeps):
                    preserve_exhausted_deep_reviews(config, run, ctx, [spec, "nope", None])
                    self.assertEqual(ctx["verifier_substeps"], bad_substeps)

    def test_preserve_exhausted_with_completed_finders_tolerates_non_dict_results(self):
        from omb_runner.verifiers.code_review import preserve_exhausted_deep_reviews
        with tempfile.TemporaryDirectory() as tmp:
            config = RunnerConfig(state_dir=Path(tmp), db_path=Path(tmp) / "db.sqlite3")
            run = {"run_id": "r1", "task_id": "T", "repo_root": tmp,
                   "base_sha": "b" * 40, "current_sha": "c" * 40}
            spec = {"role": "code-reviewer", "strategy": "code-review-deep"}
            finder = {
                "verdict": "fail", "checked_sha": "c" * 40,
                "findings": ["BLOCKER: completed finder defect"],
                "evidence": ["ev"], "unverified_items": ["finder unverified"],
            }
            ctx = {
                "merge_candidate": {"base_sha": "b" * 40, "candidate_sha": "c" * 40},
                "verification_plan": "nope",
                "verification_results": "nope",
                "verifier_substeps": {"code-reviewer": {"finders": {
                    "finder1": dict(finder), "finder2": dict(finder),
                }}},
            }
            preserve_exhausted_deep_reviews(config, run, ctx, [spec], reason="policy_candidate_changed")
            entry = ctx["verification_results"]["code-reviewer"]
            self.assertEqual(entry["verdict"], "unverified")
            self.assertIn("BLOCKER: completed finder defect", entry["findings"])

    def _paused_run(self, tmp, *, paused, malformed_ctx):
        config = RunnerConfig(state_dir=Path(tmp), db_path=Path(tmp) / "db.sqlite3")
        conn = store.connect(config.db_path)
        store.create_run(
            conn, run_id="run-paused", plan_id="p1", task_id="T",
            repo_root=tmp, base_sha="b" * 40, authorized=True,
            context=malformed_ctx, now=100,
        )
        if paused == "PAUSED_APPROVAL":
            store.commit_step(conn, "run-paused", next_state="PLAN_VALIDATED",
                              reason="setup", context=malformed_ctx, now=101)
            store.commit_step(conn, "run-paused", next_state="PAUSED_APPROVAL",
                              reason="setup", context=malformed_ctx,
                              pause_reason="needs_approval", now=102)
        else:
            for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
                store.commit_step(conn, "run-paused", next_state=st,
                                  reason="setup", context=malformed_ctx, now=101)
            store.commit_step(
                conn, "run-paused", next_state="PAUSED_QUOTA", reason="setup",
                context=malformed_ctx, pause_reason="quota_exhausted",
                resume_after=0, now=102,
            )
        return config, conn

    def test_resume_and_approve_malformed_pause_block_structured(self):
        # PAUSED_* -> BLOCKED is not an allowed direct transition; the single
        # guard must route via an allowed path and still end BLOCKED, with
        # pause/approval fields cleared (never InvalidTransitionError).
        for paused in ("PAUSED_QUOTA", "PAUSED_APPROVAL"):
            with self.subTest(paused=paused), tempfile.TemporaryDirectory() as tmp:
                ctx0 = branch_ctx(["check the diff"])
                ctx0.pop("task_snapshot")  # missing task_snapshot in merge checkpoint
                ctx0["merge_candidate"] = {"base_sha": "b" * 40, "candidate_sha": "c" * 40}
                ctx0["pending_approval_step"] = "MODEL_SELECTED"
                ctx0["question"] = "approve?"
                ctx0["paused_from_state"] = "EXECUTING"
                config, conn = self._paused_run(tmp, paused=paused, malformed_ctx=ctx0)
                try:
                    if paused == "PAUSED_QUOTA":
                        summary = state_machine.resume_run(
                            conn, config, "run-paused", now_fn=lambda: 200)
                    else:
                        summary = state_machine.approve_run(
                            conn, config, "run-paused", now_fn=lambda: 200)
                    loaded = store.load_run(conn, "run-paused")
                    events = [
                        tuple(row) for row in conn.execute(
                            "SELECT from_state, to_state FROM transition_events "
                            "WHERE run_id=? ORDER BY seq", ("run-paused",),
                        )
                    ]
                finally:
                    conn.close()
                self.assertEqual(summary["state"], "BLOCKED")
                self.assertEqual(loaded["state"], "BLOCKED")
                self.assertIsNone(loaded["pause_reason"])
                self.assertIsNone(loaded["resume_after"])
                self.assertIsNone(loaded["context"].get("pending_approval_step"))
                self.assertIsNone(loaded["context"].get("question"))
                self.assertIsNone(loaded["context"].get("pending_spec_approval"))
                # Atomic direct PAUSED_* -> BLOCKED: no phantom VERIFYING hop.
                self.assertEqual(events[-1], (paused, "BLOCKED"))
                self.assertNotIn((paused, "VERIFYING"), events)
                self.assertNotIn(("VERIFYING", "BLOCKED"), events)

    def test_model_selected_and_verifying_entry_guards_block_before_work(self):
        for entry in ("MODEL_SELECTED", "VERIFYING"):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as tmp:
                config = RunnerConfig(state_dir=Path(tmp), db_path=Path(tmp) / "db.sqlite3")
                ctx0 = branch_ctx(["check the diff"])
                ctx0["task_snapshot"] = {"task_id": "BRANCH-REVIEW"}  # missing acceptance
                ctx0["review_only"] = True
                ctx0["verification_specs"] = [{
                    "role": "code-reviewer", "strategy": "code-review-deep",
                    "read_only": True, "resources": [], "profile": None, "required": True,
                }]
                conn = store.connect(config.db_path)
                try:
                    store.create_run(
                        conn, run_id="run-entry", plan_id="p1", task_id="BRANCH-REVIEW",
                        repo_root=tmp, base_sha="b" * 40, authorized=True,
                        context=ctx0, now=100,
                    )
                    store.commit_step(conn, "run-entry", next_state="PLAN_VALIDATED",
                                      reason="setup", context=ctx0, now=101)
                    store.commit_step(conn, "run-entry", next_state="MODEL_SELECTED",
                                      reason="setup", context=ctx0, now=102)
                    if entry == "VERIFYING":
                        store.commit_step(
                            conn, "run-entry", next_state="VERIFYING", reason="setup",
                            context=ctx0, current_sha="c" * 40, now=103)
                    run = store.load_run(conn, "run-entry")

                    def forbidden(*a, **k):
                        raise AssertionError("preflight/candidate must not run")

                    with mock.patch.object(state_machine, "_verification_preflight", side_effect=forbidden), \
                         mock.patch.object(state_machine.integrations, "verifier_candidates", side_effect=forbidden), \
                         mock.patch.object(state_machine, "_pick_verifier_candidate", side_effect=forbidden):
                        if entry == "MODEL_SELECTED":
                            out = state_machine._handle_model_selected(conn, config, run, now_fn=lambda: 200)
                        else:
                            out = state_machine._handle_verifying(conn, config, run, now_fn=lambda: 200)
                finally:
                    conn.close()
                self.assertEqual(out["state"], "BLOCKED")

    def test_approve_run_blocks_malformed_checkpoint_for_every_pending_step(self):
        # approve_run must guard before mutating ctx / granting spec
        # successors for PLAN_VALIDATED and GATING pendings too, and must
        # never execute resumed work (run_now) on a malformed checkpoint.
        setups = (
            ("PLAN_VALIDATED", {"pending_spec_approval": {"paths": ["docs/x.md"]}}),
            ("GATING", {"pending_spec_approval": {
                "paths": ["docs/x.md"], "fingerprint": "fp", "sha": "c" * 40}}),
        )
        for pending, extra in setups:
            with self.subTest(pending=pending), tempfile.TemporaryDirectory() as tmp:
                ctx0 = branch_ctx(["check the diff"])
                ctx0["task_snapshot"] = {"task_id": "BRANCH-REVIEW"}  # missing acceptance
                ctx0["merge_candidate"] = {"base_sha": "b" * 40, "candidate_sha": "c" * 40}
                ctx0["pending_approval_step"] = pending
                ctx0["question"] = "approve?"
                ctx0.update(extra)
                config, conn = self._paused_run(tmp, paused="PAUSED_APPROVAL", malformed_ctx=ctx0)
                try:
                    def forbidden(*a, **k):
                        raise AssertionError("must not execute resumed work")

                    with mock.patch.object(
                        state_machine.integrations, "recommend_model", side_effect=forbidden,
                    ), mock.patch.object(
                        state_machine, "_handle_plan_validated", side_effect=forbidden,
                    ):
                        summary = state_machine.approve_run(
                            conn, config, "run-paused", note="ok",
                            allow_spec_successors=(pending == "GATING"),
                            run_now=True, now_fn=lambda: 200)
                    loaded = store.load_run(conn, "run-paused")
                    events = [
                        tuple(row) for row in conn.execute(
                            "SELECT from_state, to_state FROM transition_events "
                            "WHERE run_id=? ORDER BY seq", ("run-paused",),
                        )
                    ]
                    grants = conn.execute(
                        "SELECT COUNT(*) FROM spec_successor_grants").fetchone()[0]
                finally:
                    conn.close()
                self.assertEqual(summary["state"], "BLOCKED")
                self.assertEqual(loaded["state"], "BLOCKED")
                self.assertEqual(events[-1], ("PAUSED_APPROVAL", "BLOCKED"))
                self.assertNotIn("VERIFYING", [to for _from, to in events])
                self.assertEqual(grants, 0)
                self.assertNotIn("spec_change_approval", loaded["context"])
                self.assertNotIn("human_note", loaded["context"])
                self.assertIsNone(loaded["context"].get("pending_spec_approval"))
                self.assertIsNone(loaded["context"].get("pending_approval_step"))

    def test_approval_rejecting_malformed_checkpoint_preserves_concurrent_cancellation(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctx = branch_ctx(["check the diff"])
            ctx["task_snapshot"]["verification"] = None
            config, conn = self._paused_run(tmp, paused="PAUSED_APPROVAL", malformed_ctx=ctx)
            with closing(conn), closing(store.connect(config.db_path)) as other:
                def cancel_after_approval_read():
                    state_machine.cancel_run(other, "run-paused", reason="operator_cancelled", now_fn=lambda: 199)
                    return 200

                with self.assertRaisesRegex(state_machine.RunnerError, "^run_not_paused_for_approval:CANCELLED$"):
                    state_machine.approve_run(conn, config, "run-paused", now_fn=cancel_after_approval_read)
                self.assertEqual(store.load_run(conn, "run-paused")["state"], "CANCELLED")

    def test_unhandled_active_handlers_block_malformed_checkpoint_before_work(self):
        paths = {
            "INIT": (),
            "PLAN_VALIDATED": ("PLAN_VALIDATED",),
            "EXECUTING": ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"),
            "FIX_LOOP": ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING", "GATING", "FIX_LOOP"),
        }
        for entry, steps in paths.items():
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as tmp:
                config = RunnerConfig(state_dir=Path(tmp), db_path=Path(tmp) / "db.sqlite3")
                ctx0 = branch_ctx(["check the diff"])
                ctx0["task_snapshot"] = {"task_id": "BRANCH-REVIEW"}  # missing acceptance
                ctx0["merge_candidate"] = {"base_sha": "b" * 40, "candidate_sha": "c" * 40}
                ctx0["verification_results"] = {"stale": {"verdict": "fail"}}
                conn = store.connect(config.db_path)
                try:
                    store.create_run(
                        conn, run_id="run-active", plan_id="p1", task_id="BRANCH-REVIEW",
                        repo_root=tmp, base_sha="b" * 40, authorized=True,
                        context=ctx0, now=100,
                    )
                    for step in steps:
                        store.commit_step(conn, "run-active", next_state=step,
                                          reason="setup", context=ctx0, now=101)
                    run = store.load_run(conn, "run-active")
                    self.assertEqual(run["state"], entry)

                    def forbidden(*a, **k):
                        raise AssertionError("must not run handler work on malformed checkpoint")

                    with mock.patch.object(state_machine.integrations, "repo_status", side_effect=forbidden), \
                         mock.patch.object(state_machine.integrations, "recommend_model", side_effect=forbidden), \
                         mock.patch.object(state_machine.integrations, "check_candidates", side_effect=forbidden), \
                         mock.patch.object(state_machine, "_pick_verifier_candidate", side_effect=forbidden), \
                         mock.patch.object(state_machine, "_pick_next_candidate", side_effect=forbidden):
                        out = state_machine.HANDLERS[entry](conn, config, run, now_fn=lambda: 200)
                    loaded = store.load_run(conn, "run-active")
                    events = [
                        tuple(row) for row in conn.execute(
                            "SELECT from_state, to_state FROM transition_events "
                            "WHERE run_id=? ORDER BY seq", ("run-active",),
                        )
                    ]
                finally:
                    conn.close()
                self.assertEqual(out["state"], "BLOCKED")
                self.assertEqual(loaded["state"], "BLOCKED")
                self.assertEqual(events[-1], (entry, "BLOCKED"))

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

    def _init_git_pair(self, repo: Path):
        env = {
            **clean_git_env(),
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }

        def git(*args: str) -> str:
            proc = subprocess.run(
                ["git", "-C", str(repo), *args],
                env=env, capture_output=True, text=True, check=True,
            )
            return proc.stdout.strip()

        git("init", "-q")
        (repo / "src").mkdir(parents=True, exist_ok=True)
        (repo / "src" / "x.py").write_text("value = 1\n", encoding="utf-8")
        git("add", "src/x.py")
        git("commit", "-q", "-m", "base")
        base_sha = git("rev-parse", "HEAD")
        (repo / "src" / "x.py").write_text("value = 2\n", encoding="utf-8")
        git("add", "src/x.py")
        git("commit", "-q", "-m", "candidate")
        candidate_sha = git("rev-parse", "HEAD")
        return base_sha, candidate_sha

    def test_valid_checkpoint_normal_path_rejects_non_dict_verification_plan(self):
        # Normal deep-review path with a real git diff: non-dict or missing
        # verification_plan (alongside non-dict verification_results /
        # verifier_substeps) must never crash with AttributeError/KeyError,
        # must never pass or invoke any verifier, and must persist structured
        # unverified evidence (preserving any completed finder findings).
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            state_dir = root / "state"
            base_sha, candidate_sha = self._init_git_pair(repo)
            config = RunnerConfig(state_dir=state_dir, db_path=state_dir / "db.sqlite3")
            run = {
                "run_id": "r-normal", "task_id": "BRANCH-REVIEW",
                "repo_root": str(repo), "base_sha": base_sha,
                "current_sha": candidate_sha,
            }

            def forbidden(*args, **kwargs):
                raise AssertionError("verifier candidate must not run when verification_plan is malformed")

            bad_plans = (
                ("str", "malformed-plan"),
                ("none", None),
                ("list", ["src/x.py"]),
                ("int", 42),
                ("missing", object()),
            )
            missing_sentinel = bad_plans[-1][1]
            for label, bad_plan in bad_plans:
                with self.subTest(plan=label):
                    ctx = branch_ctx(
                        ["check the diff"],
                        merge_candidate={"base_sha": base_sha, "candidate_sha": candidate_sha},
                        verification_results="malformed-results",
                        verifier_substeps="malformed-substeps",
                    )
                    if bad_plan is not missing_sentinel:
                        ctx["verification_plan"] = bad_plan
                    records, status, _ = _run_code_review_deep(
                        None, config, run, ctx, {"role": "code-reviewer"},
                        pick_candidate_fn=forbidden, next_attempt_fn=forbidden,
                        now_fn=lambda: 0,
                    )
                    self.assertEqual((records, status), ([], "done"))
                    self.assertIsInstance(ctx["verification_results"], dict)
                    entry = ctx["verification_results"]["code-reviewer"]
                    self.assertEqual(entry["verdict"], "unverified")
                    self.assertEqual(entry["incomplete_reason"], "merge_review_diff_incomplete")
                    self.assertIn("merge_review_diff_incomplete", entry["findings"])
                    self.assertIn("merge_review_diff_incomplete", entry["unverified_items"])

            # Completed Finder findings are preserved when verification_plan is non-dict.
            ctx_resumed = branch_ctx(
                ["check the diff"],
                merge_candidate={"base_sha": base_sha, "candidate_sha": candidate_sha},
                verification_plan="malformed-plan",
                verification_results="malformed-results",
                verifier_substeps={
                    "code-reviewer": {"finders": {
                        "finder1": {
                            "verdict": "fail",
                            "checked_sha": candidate_sha,
                            "findings": ["BLOCKER: src/x.py:1 preserved finder defect"],
                            "evidence": ["src/x.py: inspected diff for value update"],
                            "unverified_items": ["finder1 unverified detail"],
                        },
                    }},
                },
            )
            records, status, _ = _run_code_review_deep(
                None, config, run, ctx_resumed, {"role": "code-reviewer"},
                pick_candidate_fn=forbidden, next_attempt_fn=forbidden,
                now_fn=lambda: 0,
            )
            self.assertEqual((records, status), ([], "done"))
            entry = ctx_resumed["verification_results"]["code-reviewer"]
            self.assertEqual(entry["verdict"], "unverified")
            self.assertEqual(entry["incomplete_reason"], "merge_review_diff_incomplete")
            self.assertIn("BLOCKER: src/x.py:1 preserved finder defect", entry["findings"])
            self.assertIn("finder1 unverified detail", entry["unverified_items"])

    def test_valid_checkpoint_normal_path_rejects_non_dict_merge_candidate(self):
        for bad_merge in ("malformed-merge", {"base_sha": "b" * 40}):
            with self.subTest(merge=bad_merge):
                ctx = branch_ctx(
                    ["check the diff"],
                    merge_candidate=bad_merge,
                    verification_results="malformed-results",
                    verifier_substeps="malformed-substeps",
                )
                records, status, entry = self._run_deep(ctx)
                self.assertEqual((records, status), ([], "done"))
                self.assertEqual(entry["verdict"], "unverified")
                self.assertIn("merge_review_revision_mismatch", entry["findings"])

    def test_valid_checkpoint_normal_path_tolerates_non_dict_preflight_and_finder_entry(self):
        # Contrast / adjacent non-dict review fields on a valid merge checkpoint:
        # non-dict verification_preflight, verification_results, and a non-dict
        # resumed finder entry must not crash with AttributeError or bypass
        # running the finder; a clean pass still completes normally.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "repo"
            repo.mkdir()
            state_dir = root / "state"
            base_sha, candidate_sha = self._init_git_pair(repo)
            config = RunnerConfig(state_dir=state_dir, db_path=state_dir / "db.sqlite3")
            run = {
                "run_id": "r-valid", "task_id": "BRANCH-REVIEW",
                "repo_root": str(repo), "base_sha": base_sha,
                "current_sha": candidate_sha,
            }
            ctx = branch_ctx(
                ["check the diff"],
                merge_candidate={"base_sha": base_sha, "candidate_sha": candidate_sha},
                verification_plan={"changed_paths": ["src/x.py"]},
                verification_preflight="malformed-preflight",
                verification_results="malformed-results",
                verifier_substeps={
                    "code-reviewer": {"finders": {"finder1": "malformed-finder"}},
                },
            )
            called_steps: list[str] = []

            def fake_cli(_cfg, _run, step, _cand, _prompt, _att, _now):
                called_steps.append(step)
                out = {
                    "role": "code-reviewer",
                    "verdict": "pass",
                    "findings": [],
                    "checked_sha": candidate_sha,
                    "evidence": ["src/x.py: reviewed the single-line value assignment change"],
                    "unverified_items": [],
                    "next_action": None,
                }
                return 0, 1, CliResult(
                    status="ok", exit_code=0, session_id=None,
                    structured_output=out, stdout_log_path="", stderr_log_path="",
                    error_detail=None, retry_after_sec=None,
                )

            with mock.patch.object(verifiers, "_run_fresh_verifier_cli", side_effect=fake_cli):
                records, status, _ = _run_code_review_deep(
                    None, config, run, ctx, {"role": "code-reviewer"},
                    pick_candidate_fn=lambda _ctx, _spec: {
                        "executor": "mock",
                        "id": "mock-profile",
                        "model": "mock",
                        "quota_group": "mock",
                    },
                    next_attempt_fn=lambda _conn, _rid, _step: 1,
                    now_fn=lambda: 0,
                )
            self.assertEqual(status, "done")
            self.assertEqual(len(records), 3)
            self.assertEqual(
                set(called_steps),
                {
                    "verify:code-reviewer:finder1",
                    "verify:code-reviewer:finder2",
                    "verify:code-reviewer:synth",
                },
            )
            entry = ctx["verification_results"]["code-reviewer"]
            self.assertEqual(entry["verdict"], "pass")
            self.assertEqual(entry["checked_sha"], candidate_sha)

    def _valid_merge_checkpoint(self):
        return {
            "base_sha": "b" * 40,
            "candidate_sha": "c" * 40,
            "merge_findings_version": MERGE_FINDINGS_VERSION,
        }

    def _create_verifying_run(self, conn, tmp, run_id, ctx):
        store.create_run(
            conn, run_id=run_id, plan_id="p1", task_id="BRANCH-REVIEW",
            repo_root=tmp, base_sha="b" * 40, authorized=True,
            context=ctx, now=100,
        )
        run = None
        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
            run = store.commit_step(
                conn, run_id, next_state=state, reason="setup",
                context=dict(run["context"]) if run else ctx,
                current_sha="c" * 40, now=101,
            )
        return run

    def test_verifying_blocks_malformed_non_dict_merge_candidate_without_crashing(self):
        for label, bad_merge in (
            ("string", "malformed-merge"),
            ("int", 7),
            ("list", ["malformed-merge"]),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                config = RunnerConfig(
                    state_dir=Path(tmp) / "state", db_path=Path(tmp) / "db.sqlite3",
                )
                conn = store.connect(config.db_path)
                try:
                    ctx = branch_ctx(["check the diff"], merge_candidate=bad_merge)
                    ctx["verification_results"] = {}
                    run = self._create_verifying_run(conn, tmp, "run-bad-merge", ctx)
                    forbidden = lambda *a, **k: (_ for _ in ()).throw(
                        AssertionError("malformed merge checkpoint must block before work")
                    )
                    with mock.patch.object(
                        state_machine, "_verification_preflight", side_effect=forbidden,
                    ), mock.patch.object(
                        state_machine, "_policy_snapshot", side_effect=forbidden,
                    ), mock.patch.object(
                        state_machine.integrations, "repo_status", side_effect=forbidden,
                    ), mock.patch.object(
                        state_machine.integrations, "run_verification_command",
                        side_effect=forbidden,
                    ), mock.patch.object(
                        state_machine, "_pick_verifier_candidate", side_effect=forbidden,
                    ), mock.patch.object(
                        state_machine, "run_cli", side_effect=forbidden,
                    ):
                        out = state_machine._handle_verifying(
                            conn, config, run, now_fn=lambda: 200,
                        )
                    self.assertEqual(out["state"], "BLOCKED", out)
                    self.assertEqual(
                        store.list_transition_events(conn, "run-bad-merge")[-1]["reason"],
                        "stale_merge_review",
                    )
                finally:
                    conn.close()

    # These checkpoint fixtures use synthetic SHAs in an empty directory.
    @mock.patch.object(state_machine, "_check_merge_checkout", lambda *args, **kwargs: True)
    def test_verifying_tolerates_non_dict_preflight(self):
        for label, bad_preflight in (
            ("string", "malformed-preflight"),
            ("int", 7),
            ("list", ["malformed-preflight"]),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                config = RunnerConfig(
                    state_dir=Path(tmp) / "state", db_path=Path(tmp) / "db.sqlite3",
                )
                conn = store.connect(config.db_path)
                try:
                    ctx = branch_ctx(
                        ["check the diff"],
                        merge_candidate=self._valid_merge_checkpoint(),
                        verification_preflight=bad_preflight,
                        verification_results={},
                    )
                    run = self._create_verifying_run(conn, tmp, "run-bad-preflight", ctx)
                    forbidden = lambda *a, **k: (_ for _ in ()).throw(
                        AssertionError("malformed preflight must refresh before downstream work")
                    )
                    with mock.patch.object(
                        state_machine, "_verification_preflight",
                        wraps=state_machine._verification_preflight,
                    ) as preflight, mock.patch.object(
                        state_machine, "_policy_snapshot", side_effect=forbidden,
                    ), mock.patch.object(
                        state_machine.integrations, "repo_status", side_effect=forbidden,
                    ), mock.patch.object(
                        state_machine.integrations, "run_verification_command",
                        side_effect=forbidden,
                    ), mock.patch.object(
                        state_machine, "_pick_verifier_candidate", side_effect=forbidden,
                    ), mock.patch.object(
                        state_machine, "run_cli", side_effect=forbidden,
                    ):
                        out = state_machine._handle_verifying(
                            conn, config, run, now_fn=lambda: 200,
                        )
                    self.assertEqual(out["state"], "GATING", out)
                    self.assertTrue(preflight.called)
                    self.assertEqual(
                        store.list_transition_events(conn, "run-bad-preflight")[-1]["reason"],
                        "verifying_complete",
                    )
                    self.assertNotIn("verification_preflight", out["context"])
                finally:
                    conn.close()

    def test_verifying_malformed_preflight_refreshes_required_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = RunnerConfig(
                state_dir=Path(tmp) / "state", db_path=Path(tmp) / "db.sqlite3",
            )
            conn = store.connect(config.db_path)
            try:
                ctx = branch_ctx(
                    ["check the diff"],
                    merge_candidate=self._valid_merge_checkpoint(),
                    verification_preflight="malformed-preflight",
                    verification_results={},
                )
                ctx["task_snapshot"]["verification"] = ["echo ok"]
                run = self._create_verifying_run(conn, tmp, "run-refresh-preflight", ctx)
                with mock.patch.object(
                    state_machine, "_check_merge_checkout", return_value=True,
                ), mock.patch.object(
                    state_machine, "_policy_paths", return_value=[],
                ), mock.patch.object(
                    state_machine, "_policy_snapshot", return_value="fp",
                ), mock.patch.object(
                    state_machine.integrations, "repo_status",
                    return_value=(0, {"status": "ok", "result": {
                        "head": "c" * 40, "dirty": False, "changes": [],
                    }}, ""),
                ), mock.patch.object(
                    state_machine.integrations, "run_verification_command",
                    return_value=(0, False),
                ) as run_command, mock.patch.object(
                    state_machine, "_pick_verifier_candidate",
                    side_effect=AssertionError("preflight should run commands before candidates"),
                ), mock.patch.object(
                    state_machine, "run_cli",
                    side_effect=AssertionError("model must not run"),
                ):
                    out = state_machine._handle_verifying(
                        conn, config, run, now_fn=lambda: 200,
                    )
                self.assertEqual(out["state"], "VERIFYING", out)
                self.assertEqual(
                    store.list_transition_events(conn, "run-refresh-preflight")[-1]["reason"],
                    "policy_preflight_passed",
                )
                run_command.assert_called_once()
                self.assertEqual(run_command.call_args.args[0], "echo ok")
                self.assertIsInstance(out["context"]["verification_preflight"], dict)
            finally:
                conn.close()

    # These checkpoint fixtures use synthetic SHAs in an empty directory.
    @mock.patch.object(state_machine, "_check_merge_checkout", lambda *args, **kwargs: True)
    def test_verifying_tolerates_non_dict_results(self):
        for label, bad_results in (
            ("string", "malformed-results"),
            ("int", 42),
            ("list", ["malformed-results"]),
            ("none", None),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                config = RunnerConfig(
                    state_dir=Path(tmp) / "state", db_path=Path(tmp) / "db.sqlite3",
                )
                conn = store.connect(config.db_path)
                try:
                    ctx = branch_ctx(
                        ["check the diff"],
                        merge_candidate=self._valid_merge_checkpoint(),
                        verification_results=bad_results,
                    )
                    ctx["verification_preflight_invalidated"] = True
                    run = self._create_verifying_run(conn, tmp, "run-bad-results", ctx)
                    forbidden = lambda *a, **k: (_ for _ in ()).throw(
                        AssertionError("malformed results must not run downstream work")
                    )
                    with mock.patch.object(
                        state_machine, "_verification_preflight", side_effect=forbidden,
                    ), mock.patch.object(
                        state_machine.integrations, "repo_status", side_effect=forbidden,
                    ), mock.patch.object(
                        state_machine, "_pick_verifier_candidate", side_effect=forbidden,
                    ), mock.patch.object(
                        state_machine, "run_cli", side_effect=forbidden,
                    ):
                        out = state_machine._handle_verifying(
                            conn, config, run, now_fn=lambda: 200,
                        )
                    self.assertEqual(out["state"], "GATING", out)
                    self.assertEqual(
                        store.list_transition_events(conn, "run-bad-results")[-1]["reason"],
                        "verifying_complete",
                    )
                    self.assertEqual(out["context"]["verification_results"], {})
                finally:
                    conn.close()

    # These checkpoint fixtures use synthetic SHAs in an empty directory.
    @mock.patch.object(state_machine, "_check_merge_checkout", lambda *args, **kwargs: True)
    def test_verifying_malformed_results_do_not_skip_required_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = RunnerConfig(
                state_dir=Path(tmp) / "state", db_path=Path(tmp) / "db.sqlite3",
            )
            conn = store.connect(config.db_path)
            try:
                spec = {
                    "role": "code-reviewer", "read_only": True, "resources": [],
                    "profile": None, "required": True,
                }
                ctx = branch_ctx(
                    ["check the diff"],
                    merge_candidate=self._valid_merge_checkpoint(),
                    verification_results="malformed-results",
                    verification_specs=[spec],
                )
                ctx["verification_preflight_invalidated"] = True
                run = self._create_verifying_run(conn, tmp, "run-results-required", ctx)
                with mock.patch.object(
                    state_machine, "_verification_preflight",
                    side_effect=AssertionError("invalidated preflight must not refresh"),
                ), mock.patch.object(
                    state_machine.integrations, "repo_status",
                    side_effect=AssertionError("blocked before checkout check"),
                ), mock.patch.object(
                    state_machine, "_pick_verifier_candidate", return_value=None,
                ) as pick, mock.patch.object(
                    state_machine, "run_cli",
                    side_effect=AssertionError("model must not run"),
                ):
                    out = state_machine._handle_verifying(
                        conn, config, run, now_fn=lambda: 200,
                    )
                self.assertEqual(out["state"], "BLOCKED", out)
                self.assertEqual(
                    store.list_transition_events(conn, "run-results-required")[-1]["reason"],
                    "verifying_no_unblocked_candidates",
                )
                pick.assert_called_once()
                self.assertEqual(pick.call_args.args[1], spec)
            finally:
                conn.close()


MALFORMED_LEASE_VALUES = (
    ("truthy_dict", {"shared-db": True}),
    ("non_list_string", "shared-db"),
    ("int", 7),
    ("true", True),
    ("null", None),
    ("false", False),
    ("zero", 0),
    ("empty_string", ""),
    ("empty_dict", {}),
    ("tuple", ("shared-db",)),
    ("null_item", ["shared-db", None]),
    ("blank_item", ["shared-db", "  "]),
    ("empty_item", [""]),
    ("int_item", [1]),
    ("bool_item", [True]),
    ("dict_item", [{"shared-db": True}]),
    ("nested_item", [["shared-db"]]),
    ("nul_item", ["shared\0db"]),
)


class LeaseValidationTests(CandidateScopeTestCase):
    def test_valid_missing_and_empty_lease_inputs_stay_valid(self):
        valid_tasks = (
            {},
            {"write_paths": [], "resources": []},
            {"write_paths": ["src/x.py"]},
            {"resources": ["shared-db"]},
            {"write_paths": ["packages/pkg a/lib.py"], "resources": ["shared-db", "app:demo"]},
        )
        for task in valid_tasks:
            with self.subTest(task=task):
                self.assertEqual(lease_errors(task), [])
                self.assertEqual(checkpoint_lease_errors({"task_snapshot": task}), [])
                self.assertIsNone(state_machine._malformed_checkpoint_reason({"task_snapshot": task}))
        self.assertEqual(lease_lists({}), ([], []))
        self.assertEqual(
            lease_lists({"write_paths": ["src/x.py"], "resources": ["shared-db"]}),
            (["src/x.py"], ["shared-db"]),
        )

    def test_malformed_lease_fields_and_entries_are_structured_errors(self):
        for field in ("write_paths", "resources"):
            for label, bad in MALFORMED_LEASE_VALUES:
                with self.subTest(field=field, case=label):
                    task = {field: bad}
                    errors = lease_errors(task)
                    self.assertTrue(errors)
                    self.assertTrue(all(
                        error.startswith(f"{MALFORMED_LEASE_PREFIX}:{field}:")
                        for error in errors
                    ), errors)
                    self.assertTrue(checkpoint_lease_errors({"task_snapshot": task}))
                    ctx = {"task_snapshot": {"task_id": "T", **task}}
                    self.assertEqual(
                        state_machine._malformed_checkpoint_reason(ctx),
                        MALFORMED_LEASE_PREFIX,
                    )
                    with self.assertRaises(MalformedCheckpointError) as raised:
                        lease_lists(task)
                    self.assertTrue(all(
                        error.startswith(MALFORMED_LEASE_PREFIX)
                        for error in raised.exception.errors
                    ))

    def test_lease_errors_do_not_require_exception_suppression(self):
        for bad in ({"shared-db": True}, None, False, 0, "", {}, ["ok", None]):
            with self.subTest(bad=bad):
                task = {"acceptance": ["ok"], "write_paths": [], "resources": bad}
                self.assertTrue(lease_errors(task))
                self.assertTrue(checkpoint_lease_errors({"task_snapshot": task}))


class LeaseCheckpointIntegrationTests(CandidateScopeTestCase):
    def _holder_lease(self, conn, tmp, resource="shared-db"):
        store.create_run(
            conn, run_id="holder-run", plan_id="p1", task_id="holder",
            repo_root=tmp, base_sha="a" * 40, authorized=True, context={}, now=100,
        )
        keys = store.build_resource_keys(tmp, [], [resource])
        ok, conflicts = store.acquire_leases(
            conn, run_id="holder-run", owner_step="EXECUTING",
            resource_keys=keys, now=100, ttl_sec=1800,
        )
        self.assertTrue(ok)
        self.assertEqual(conflicts, [])
        return keys

    def _create_run(self, conn, tmp, run_id, ctx, states, **kwargs):
        store.create_run(
            conn, run_id=run_id, plan_id="p1", task_id="T",
            repo_root=tmp, base_sha="b" * 40, authorized=True,
            context=ctx, now=100,
        )
        last = None
        for state in states:
            last = store.commit_step(
                conn, run_id, next_state=state, reason="setup",
                context=dict(last["context"]) if last else ctx,
                current_sha="c" * 40, now=101, **kwargs,
            )
        return last or store.load_run(conn, run_id)

    def _base_task(self, **extra):
        task = {
            "task_id": "T", "goal": "g", "acceptance": ["ok"],
            "write_paths": [], "resources": [],
        }
        task.update(extra)
        return task

    def test_model_selected_blocks_malformed_leases_and_preserves_competing_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = RunnerConfig(state_dir=Path(tmp) / "state", db_path=Path(tmp) / "db.sqlite3")
            conn = store.connect(config.db_path)
            try:
                holder_keys = self._holder_lease(conn, tmp)
                ctx = {"task_snapshot": self._base_task(resources={"shared-db": True})}
                self._create_run(conn, tmp, "run-bad", ctx, ("PLAN_VALIDATED", "MODEL_SELECTED"))
                run = store.load_run(conn, "run-bad")
                with mock.patch.object(
                    state_machine, "run_cli", side_effect=AssertionError("model must not run"),
                ):
                    out = state_machine._handle_model_selected(
                        conn, config, run, now_fn=lambda: 200,
                    )
                self.assertEqual(out["state"], "BLOCKED", out)
                self.assertEqual(
                    store.list_transition_events(conn, "run-bad")[-1]["reason"],
                    MALFORMED_LEASE_PREFIX,
                )
                self.assertTrue(out["context"]["lease_input_errors"])
                self.assertIn("resources", str(out["context"]["lease_input_errors"]))
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM resource_leases WHERE run_id='run-bad'"
                    ).fetchone()[0],
                    0,
                )
                self.assertEqual(
                    [dict(r) for r in conn.execute(
                        "SELECT resource_key, run_id FROM resource_leases WHERE resource_key=?",
                        (holder_keys[0],),
                    )],
                    [{"resource_key": holder_keys[0], "run_id": "holder-run"}],
                )

                # Positive control: a valid task requesting the same resource
                # must still respect the real competing SQLite lease.
                ctx_ok = {"task_snapshot": self._base_task(resources=["shared-db"])}
                self._create_run(
                    conn, tmp, "run-conflict", ctx_ok, ("PLAN_VALIDATED", "MODEL_SELECTED"),
                )
                out_ok = state_machine._handle_model_selected(
                    conn, config, store.load_run(conn, "run-conflict"), now_fn=lambda: 200,
                )
                self.assertEqual(out_ok["state"], "PAUSED_APPROVAL", out_ok)
                self.assertEqual(
                    store.list_transition_events(conn, "run-conflict")[-1]["reason"],
                    "resource_lease_conflict",
                )
                self.assertEqual(out_ok["pause_reason"], "resource_conflict")
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM resource_leases WHERE run_id='run-conflict'"
                    ).fetchone()[0],
                    0,
                )
            finally:
                conn.close()

    def test_resume_run_blocks_malformed_leases_and_preserves_conflict_behavior(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = RunnerConfig(state_dir=Path(tmp) / "state", db_path=Path(tmp) / "db.sqlite3")
            conn = store.connect(config.db_path)
            try:
                holder_keys = self._holder_lease(conn, tmp)
                ctx_bad = {
                    "task_snapshot": self._base_task(resources={"shared-db": True}),
                    "paused_from_state": "EXECUTING",
                    "pending_approval_step": "MODEL_SELECTED",
                }
                self._create_run(
                    conn, tmp, "run-bad", ctx_bad,
                    ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "PAUSED_QUOTA"),
                    pause_reason="quota_exhausted", resume_after=0,
                )
                with mock.patch.object(
                    state_machine, "drive", side_effect=AssertionError("drive must not run"),
                ):
                    out = state_machine.resume_run(conn, config, "run-bad", now_fn=lambda: 200)
                self.assertEqual(out["state"], "BLOCKED", out)
                self.assertEqual(
                    store.list_transition_events(conn, "run-bad")[-1]["reason"],
                    MALFORMED_LEASE_PREFIX,
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM resource_leases WHERE run_id='run-bad'"
                    ).fetchone()[0],
                    0,
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT run_id FROM resource_leases WHERE resource_key=?",
                        (holder_keys[0],),
                    ).fetchone()[0],
                    "holder-run",
                )

                # Positive control: valid task retains quota-resume conflict.
                ctx_conflict = {
                    "task_snapshot": self._base_task(resources=["shared-db"]),
                    "paused_from_state": "EXECUTING",
                }
                self._create_run(
                    conn, tmp, "run-conflict", ctx_conflict,
                    ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "PAUSED_QUOTA"),
                    pause_reason="quota_exhausted", resume_after=0,
                )
                with mock.patch.object(
                    state_machine, "drive", side_effect=AssertionError("drive must not run"),
                ):
                    out_conflict = state_machine.resume_run(
                        conn, config, "run-conflict", now_fn=lambda: 200,
                    )
                self.assertEqual(out_conflict["state"], "PAUSED_APPROVAL", out_conflict)
                self.assertEqual(
                    store.list_transition_events(conn, "run-conflict")[-1]["reason"],
                    "resource_lease_conflict_on_quota_resume",
                )
                self.assertEqual(out_conflict["pause_reason"], "resource_conflict")

                # Valid quota job with optional lease-field omission still resumes.
                ctx_valid = {
                    "task_snapshot": {"task_id": "T", "goal": "g", "acceptance": ["ok"], "write_paths": ["a.py"]},
                    "paused_from_state": "EXECUTING",
                }
                self._create_run(
                    conn, tmp, "run-valid", ctx_valid,
                    ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "PAUSED_QUOTA"),
                    pause_reason="quota_exhausted", resume_after=0,
                )
                with mock.patch.object(
                    state_machine, "drive", return_value={"state": "EXECUTING"},
                ) as drive:
                    state_machine.resume_run(conn, config, "run-valid", now_fn=lambda: 200)
                drive.assert_called_once()
                self.assertEqual(store.load_run(conn, "run-valid")["state"], "EXECUTING")
            finally:
                conn.close()

    def test_approve_run_blocks_malformed_leases_and_preserves_conflict_behavior(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = RunnerConfig(state_dir=Path(tmp) / "state", db_path=Path(tmp) / "db.sqlite3")
            conn = store.connect(config.db_path)
            try:
                holder_keys = self._holder_lease(conn, tmp)
                ctx_bad = {
                    "task_snapshot": self._base_task(write_paths={"src/x.py": True}),
                    "pending_approval_step": "MODEL_SELECTED",
                    "question": "approve?",
                }
                self._create_run(
                    conn, tmp, "run-bad", ctx_bad,
                    ("PLAN_VALIDATED", "MODEL_SELECTED", "PAUSED_APPROVAL"),
                    pause_reason="needs_approval",
                )
                with mock.patch.object(
                    state_machine, "drive", side_effect=AssertionError("drive must not run"),
                ):
                    out = state_machine.approve_run(
                        conn, config, "run-bad", note="should not persist",
                        run_now=True, now_fn=lambda: 200,
                    )
                self.assertEqual(out["state"], "BLOCKED", out)
                loaded = store.load_run(conn, "run-bad")
                self.assertNotIn("human_note", loaded["context"])
                self.assertIsNone(loaded["context"].get("pending_approval_step"))
                self.assertTrue(loaded["context"]["lease_input_errors"])
                self.assertIn("write_paths", str(loaded["context"]["lease_input_errors"]))
                self.assertEqual(
                    conn.execute(
                        "SELECT COUNT(*) FROM resource_leases WHERE run_id='run-bad'"
                    ).fetchone()[0],
                    0,
                )
                self.assertEqual(
                    conn.execute(
                        "SELECT run_id FROM resource_leases WHERE resource_key=?",
                        (holder_keys[0],),
                    ).fetchone()[0],
                    "holder-run",
                )

                # Positive control: valid task still observes competing lease on approve.
                ctx_conflict = {
                    "task_snapshot": self._base_task(resources=["shared-db"]),
                    "pending_approval_step": "MODEL_SELECTED",
                }
                self._create_run(
                    conn, tmp, "run-conflict", ctx_conflict,
                    ("PLAN_VALIDATED", "MODEL_SELECTED", "PAUSED_APPROVAL"),
                    pause_reason="needs_approval",
                )
                with self.assertRaisesRegex(
                    state_machine.RunnerError, "resource_lease_conflict_on_approve",
                ):
                    state_machine.approve_run(
                        conn, config, "run-conflict", now_fn=lambda: 200,
                    )
                self.assertEqual(store.load_run(conn, "run-conflict")["state"], "PAUSED_APPROVAL")
                self.assertEqual(
                    conn.execute(
                        "SELECT run_id FROM resource_leases WHERE resource_key=?",
                        (holder_keys[0],),
                    ).fetchone()[0],
                    "holder-run",
                )
            finally:
                conn.close()

    def test_direct_checkpoint_handlers_block_malformed_leases_before_work(self):
        cases = (
            ("INIT", (), "resources", state_machine._handle_init),
            ("PLAN_VALIDATED", ("PLAN_VALIDATED",), "write_paths", state_machine._handle_plan_validated),
            ("MODEL_SELECTED", ("PLAN_VALIDATED", "MODEL_SELECTED"), "resources", state_machine._handle_model_selected),
            ("EXECUTING", ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"), "resources", state_machine._handle_executing),
            ("VERIFYING", ("PLAN_VALIDATED", "MODEL_SELECTED", "VERIFYING"), "write_paths", state_machine._handle_verifying),
            ("GATING", ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING"), "resources", state_machine._handle_gating),
            ("FIX_LOOP", ("PLAN_VALIDATED", "MODEL_SELECTED", "VERIFYING", "GATING", "FIX_LOOP"), "resources", state_machine._handle_fix_loop),
        )
        for entry, steps, field, handler in cases:
            with self.subTest(entry=entry, field=field), tempfile.TemporaryDirectory() as tmp:
                config = RunnerConfig(state_dir=Path(tmp) / "state", db_path=Path(tmp) / "db.sqlite3")
                conn = store.connect(config.db_path)
                try:
                    ctx0 = branch_ctx(["check the diff"])
                    ctx0["task_snapshot"]["write_paths"] = []
                    ctx0["task_snapshot"]["resources"] = []
                    ctx0["task_snapshot"][field] = {"shared-db": True}
                    ctx0["review_only"] = True
                    run = self._create_run(conn, tmp, "run-direct", ctx0, steps)

                    def forbidden(*a, **k):
                        raise AssertionError("handler work must not run on malformed lease checkpoint")

                    with mock.patch.object(state_machine.integrations, "repo_status", side_effect=forbidden), \
                         mock.patch.object(state_machine.integrations, "recommend_model", side_effect=forbidden), \
                         mock.patch.object(state_machine.integrations, "check_candidates", side_effect=forbidden), \
                         mock.patch.object(state_machine, "_verification_preflight", side_effect=forbidden), \
                         mock.patch.object(state_machine, "_pick_verifier_candidate", side_effect=forbidden), \
                         mock.patch.object(state_machine, "_pick_next_candidate", side_effect=forbidden), \
                         mock.patch.object(state_machine, "run_cli", side_effect=forbidden):
                        out = handler(conn, config, run, now_fn=lambda: 200)
                finally:
                    conn.close()
                self.assertEqual(out["state"], "BLOCKED", out)
                self.assertEqual(out["context"]["lease_input_errors"][0].split(":")[0], MALFORMED_LEASE_PREFIX)

    def test_direct_preflight_blocks_malformed_leases_before_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = RunnerConfig(state_dir=Path(tmp) / "state", db_path=Path(tmp) / "db.sqlite3")
            conn = store.connect(config.db_path)
            try:
                ctx = {"task_snapshot": {
                    "task_id": "T", "write_paths": [], "resources": {"shared-db": True},
                }}
                self._create_run(
                    conn, tmp, "run-preflight", ctx,
                    ("PLAN_VALIDATED", "MODEL_SELECTED", "VERIFYING"),
                )
                run = store.load_run(conn, "run-preflight")
                with mock.patch.object(
                    state_machine.integrations, "repo_status",
                    side_effect=AssertionError("repo_status must not run"),
                ), mock.patch.object(
                    state_machine.integrations, "run_verification_command",
                    side_effect=AssertionError("command must not run"),
                ), mock.patch.object(
                    state_machine, "run_cli",
                    side_effect=AssertionError("model must not run"),
                ):
                    out = state_machine._verification_preflight(
                        conn, config, run, dict(run["context"]), lambda: 200,
                    )
                self.assertEqual(out["state"], "BLOCKED", out)
                self.assertEqual(
                    store.list_transition_events(conn, "run-preflight")[-1]["reason"],
                    MALFORMED_LEASE_PREFIX,
                )
                self.assertIn(MALFORMED_LEASE_PREFIX, out["context"]["verification_plan_error"])
                self.assertTrue(out["context"]["lease_input_errors"])
            finally:
                conn.close()

    def test_omitted_write_paths_execution_path_uses_empty_scope_and_releases_lease(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            repo.mkdir()

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", str(repo), *args], env=clean_git_env(), text=True,
                ).strip()

            git("init", "-q")
            git("-c", "user.name=Runner Test", "-c", "user.email=runner@example.invalid",
                "commit", "--allow-empty", "-qm", "Base")
            base = git("rev-parse", "HEAD")
            git("-c", "user.name=Runner Test", "-c", "user.email=runner@example.invalid",
                "commit", "--allow-empty", "-qm", "Candidate with no file changes")
            config = RunnerConfig(state_dir=Path(tmp) / "state", db_path=Path(tmp) / "db.sqlite3")
            conn = store.connect(config.db_path)
            try:
                store.create_run(
                    conn, run_id="holder-run", plan_id="p1", task_id="holder",
                    repo_root=tmp, base_sha="a" * 40, authorized=True, context={}, now=100,
                )
                holder_keys = store.build_resource_keys(tmp, [], ["other-shared"])
                ok, conflicts = store.acquire_leases(
                    conn, run_id="holder-run", owner_step="EXECUTING",
                    resource_keys=holder_keys, now=100, ttl_sec=1800,
                )
                self.assertTrue(ok)
                self.assertEqual(conflicts, [])

                task = {
                    "task_id": "T", "goal": "Fix add", "acceptance": ["ok"],
                    "verification": [], "resources": ["shared-db"],
                }
                cand = {
                    "id": "local-test", "executor": "codex", "model": "test-model",
                    "effort": "high", "environment": "local", "quota_group": "test-group",
                }
                ctx = {
                    "task_snapshot": task,
                    "selector_input": {
                        "task_id": "T", "goal": "Fix add", "acceptance": ["ok"],
                        "required_tools": ["repository", "shell"],
                    },
                    "candidates": [cand],
                    "active_candidate_idx": 0,
                    "blocked_quota_groups": [],
                    "disabled_profiles": [],
                    "quota_resets": [],
                    "resume_sessions": {},
                    "catalog_path": str(Path(tmp) / "catalog.json"),
                }
                expected_keys = store.build_resource_keys(tmp, [], ["shared-db"])
                self.assertEqual(expected_keys, ["res:shared-db"])

                def _lease_rows(run_id):
                    return [dict(row) for row in conn.execute(
                        "SELECT resource_key, run_id FROM resource_leases ORDER BY resource_key",
                    ) if row["run_id"] == run_id]

                # Normal path: omitted write_paths acquires only the shared
                # resource lease, builds the real worker prompt with an empty
                # write scope, dispatches the mocked worker, then releases the
                # lease when gating completes.
                self._create_run(
                    conn, str(repo), "run-omit", ctx, ("PLAN_VALIDATED", "MODEL_SELECTED"), base_sha=base,
                )
                out = state_machine._handle_model_selected(
                    conn, config, store.load_run(conn, "run-omit"), now_fn=lambda: 200,
                )
                self.assertEqual(out["state"], "EXECUTING", out)
                self.assertNotIn("lease_input_errors", out["context"])
                rows = [dict(row) for row in conn.execute(
                    "SELECT resource_key, run_id FROM resource_leases WHERE run_id='run-omit' ORDER BY resource_key",
                )]
                self.assertEqual(rows, [{"resource_key": expected_keys[0], "run_id": "run-omit"}])
                self.assertFalse(any(row["resource_key"].startswith("write:") for row in rows))

                requests = []

                def _ok_dispatch(req, cfg):
                    requests.append(req)
                    return CliResult(
                        status="ok", exit_code=0, session_id="ses-ok",
                        structured_output={
                            "status": "completed", "changed_files": [], "commit_sha": None,
                            "test_summary": "ok", "remaining_issues": [], "question": None,
                        },
                        stdout_log_path="", stderr_log_path="", error_detail=None,
                        retry_after_sec=None,
                    )

                with mock.patch.object(
                    state_machine.integrations, "check_candidates",
                    return_value=(0, {"candidates": [cand]}, ""),
                ), mock.patch.object(
                    state_machine, "run_cli", side_effect=_ok_dispatch,
                ):
                    out = state_machine._handle_executing(
                        conn, config, store.load_run(conn, "run-omit"), now_fn=lambda: 300,
                    )
                self.assertEqual(out["state"], "GATING", out)
                self.assertEqual(len(requests), 1)
                self.assertIn("수정 허용 파일(write_paths): []", requests[0].prompt)
                loaded = store.load_run(conn, "run-omit")
                self.assertEqual(loaded["context"]["task_snapshot"], task)
                self.assertNotIn("write_paths", loaded["context"]["task_snapshot"])

                with mock.patch.object(
                    state_machine.integrations, "run_verification_command",
                    side_effect=AssertionError("verification must not run"),
                ), mock.patch.object(
                    state_machine.integrations, "committed_changes", return_value={},
                ):
                    out = state_machine._handle_gating(
                        conn, config, loaded, now_fn=lambda: 400,
                    )
                self.assertEqual(out["state"], "DONE", out)
                self.assertEqual(_lease_rows("run-omit"), [])
                self.assertEqual(
                    _lease_rows("holder-run"),
                    [{"resource_key": holder_keys[0], "run_id": "holder-run"}],
                )

                # Simulated failure path: the worker still receives the empty
                # write scope and the shared lease is released on BLOCKED.
                self._create_run(
                    conn, tmp, "run-fail", ctx, ("PLAN_VALIDATED", "MODEL_SELECTED"),
                )
                out = state_machine._handle_model_selected(
                    conn, config, store.load_run(conn, "run-fail"), now_fn=lambda: 500,
                )
                self.assertEqual(out["state"], "EXECUTING", out)
                fail_requests = []

                def _fail_dispatch(req, cfg):
                    fail_requests.append(req)
                    return CliResult(
                        status="nonzero_exit", exit_code=2, session_id=None,
                        structured_output=None, stdout_log_path="", stderr_log_path="",
                        error_detail="simulated_worker_failure", retry_after_sec=None,
                    )

                with mock.patch.object(
                    state_machine.integrations, "check_candidates",
                    return_value=(0, {"candidates": [cand]}, ""),
                ), mock.patch.object(
                    state_machine, "run_cli", side_effect=_fail_dispatch,
                ):
                    out = state_machine._handle_executing(
                        conn, config, store.load_run(conn, "run-fail"), now_fn=lambda: 600,
                    )
                self.assertEqual(out["state"], "BLOCKED", out)
                self.assertEqual(len(fail_requests), 1)
                self.assertIn("수정 허용 파일(write_paths): []", fail_requests[0].prompt)
                self.assertEqual(_lease_rows("run-fail"), [])
                self.assertEqual(
                    _lease_rows("holder-run"),
                    [{"resource_key": holder_keys[0], "run_id": "holder-run"}],
                )
            finally:
                conn.close()

    def test_execution_path_write_paths_variants_and_malformed_rejection(self):
        cand = {
            "id": "local-test", "executor": "codex", "model": "test-model",
            "effort": "high", "environment": "local", "quota_group": "test-group",
        }
        for label, write_paths, expected_line, expected_write_keys in (
            ("explicit_empty", [], "수정 허용 파일(write_paths): []", []),
            (
                "nonempty",
                ["src/app.py"],
                '수정 허용 파일(write_paths): ["src/app.py"]',
                ["src/app.py"],
            ),
        ):
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                config = RunnerConfig(state_dir=Path(tmp) / "state", db_path=Path(tmp) / "db.sqlite3")
                conn = store.connect(config.db_path)
                try:
                    task = {
                        "task_id": "T", "goal": "Fix add", "acceptance": ["ok"],
                        "verification": [], "write_paths": list(write_paths),
                        "resources": ["shared-db"],
                    }
                    ctx = {
                        "task_snapshot": task,
                        "selector_input": {
                            "task_id": "T", "goal": "Fix add", "acceptance": ["ok"],
                            "required_tools": ["repository", "shell"],
                        },
                        "candidates": [cand],
                        "active_candidate_idx": 0,
                        "blocked_quota_groups": [],
                        "disabled_profiles": [],
                        "quota_resets": [],
                        "resume_sessions": {},
                        "catalog_path": str(Path(tmp) / "catalog.json"),
                    }
                    self._create_run(
                        conn, tmp, "run-variant", ctx, ("PLAN_VALIDATED", "MODEL_SELECTED"),
                    )
                    out = state_machine._handle_model_selected(
                        conn, config, store.load_run(conn, "run-variant"), now_fn=lambda: 200,
                    )
                    self.assertEqual(out["state"], "EXECUTING", out)
                    expected_keys = store.build_resource_keys(
                        tmp, expected_write_keys, ["shared-db"],
                    )
                    rows = [dict(row) for row in conn.execute(
                        "SELECT resource_key FROM resource_leases WHERE run_id='run-variant' ORDER BY resource_key",
                    )]
                    self.assertEqual([row["resource_key"] for row in rows], expected_keys)
                    requests = []

                    def _dispatch(req, cfg):
                        requests.append(req)
                        return CliResult(
                            status="ok", exit_code=0, session_id=None,
                            structured_output={
                                "status": "completed", "changed_files": [],
                                "commit_sha": None, "test_summary": "ok",
                                "remaining_issues": [], "question": None,
                            },
                            stdout_log_path="", stderr_log_path="", error_detail=None,
                            retry_after_sec=None,
                        )

                    with mock.patch.object(
                        state_machine.integrations, "check_candidates",
                        return_value=(0, {"candidates": [cand]}, ""),
                    ), mock.patch.object(
                        state_machine.integrations, "repo_status",
                        return_value=(0, {"status": "ok", "result": {
                            "head": "c" * 40, "dirty": False, "changes": [],
                        }}, ""),
                    ), mock.patch.object(
                        state_machine, "run_cli", side_effect=_dispatch,
                    ):
                        out = state_machine._handle_executing(
                            conn, config, store.load_run(conn, "run-variant"), now_fn=lambda: 300,
                        )
                    self.assertEqual(out["state"], "GATING", out)
                    self.assertEqual(len(requests), 1)
                    self.assertIn(expected_line, requests[0].prompt)
                    self.assertEqual(
                        store.load_run(conn, "run-variant")["context"]["task_snapshot"], task,
                    )
                finally:
                    conn.close()

        malformed = (
            ("null", None),
            ("container", {"src/app.py": True}),
            ("string", "src/app.py"),
            ("null_item", ["src/app.py", None]),
            ("blank_item", ["src/app.py", "  "]),
            ("int_item", [1]),
            ("dict_item", [{"src/app.py": True}]),
            ("nul_item", ["src/app\0.py"]),
        )
        for label, bad in malformed:
            with self.subTest(case=f"malformed_{label}"), tempfile.TemporaryDirectory() as tmp:
                config = RunnerConfig(state_dir=Path(tmp) / "state", db_path=Path(tmp) / "db.sqlite3")
                conn = store.connect(config.db_path)
                try:
                    ctx = {
                        "task_snapshot": {
                            "task_id": "T", "goal": "Fix add", "acceptance": ["ok"],
                            "verification": [], "resources": ["shared-db"],
                            "write_paths": bad,
                        },
                        "selector_input": {
                            "task_id": "T", "goal": "Fix add", "acceptance": ["ok"],
                            "required_tools": ["repository", "shell"],
                        },
                        "candidates": [cand],
                        "active_candidate_idx": 0,
                        "blocked_quota_groups": [],
                        "disabled_profiles": [],
                        "quota_resets": [],
                        "resume_sessions": {},
                        "catalog_path": str(Path(tmp) / "catalog.json"),
                    }
                    self._create_run(
                        conn, tmp, "run-bad", ctx, ("PLAN_VALIDATED", "MODEL_SELECTED"),
                    )
                    with mock.patch.object(
                        state_machine, "run_cli",
                        side_effect=AssertionError("malformed checkpoint must not dispatch"),
                    ):
                        out = state_machine._handle_model_selected(
                            conn, config, store.load_run(conn, "run-bad"), now_fn=lambda: 200,
                        )
                    self.assertEqual(out["state"], "BLOCKED", out)
                    self.assertEqual(
                        store.list_transition_events(conn, "run-bad")[-1]["reason"],
                        MALFORMED_LEASE_PREFIX,
                    )
                    self.assertEqual(
                        conn.execute(
                            "SELECT COUNT(*) FROM resource_leases WHERE run_id='run-bad'"
                        ).fetchone()[0],
                        0,
                    )
                finally:
                    conn.close()

    def test_valid_review_only_quota_and_gui_jobs_preserve_locks(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = RunnerConfig(state_dir=Path(tmp) / "state", db_path=Path(tmp) / "db.sqlite3")
            conn = store.connect(config.db_path)
            try:
                review_ctx = {
                    "review_only": True,
                    "task_snapshot": {
                        "task_id": "BRANCH-REVIEW", "goal": "review", "acceptance": ["ok"],
                        "write_paths": [], "resources": [],
                    },
                }
                self._create_run(
                    conn, tmp, "run-review", review_ctx, ("PLAN_VALIDATED", "MODEL_SELECTED"),
                )
                out = state_machine._handle_model_selected(
                    conn, config, store.load_run(conn, "run-review"), now_fn=lambda: 200,
                )
                self.assertEqual(out["state"], "VERIFYING", out)

                gui_ctx = {"task_snapshot": self._base_task(resources=["app:demo"])}
                self._create_run(
                    conn, tmp, "run-gui", gui_ctx, ("PLAN_VALIDATED", "MODEL_SELECTED"),
                )
                out = state_machine._handle_model_selected(
                    conn, config, store.load_run(conn, "run-gui"), now_fn=lambda: 200,
                )
                self.assertEqual(out["state"], "EXECUTING", out)
                keys = store.build_resource_keys(tmp, [], ["app:demo"])
                rows = [r["resource_key"] for r in conn.execute(
                    "SELECT resource_key FROM resource_leases WHERE run_id='run-gui'",
                )]
                self.assertEqual(rows, keys)
            finally:
                conn.close()


class CandidateScopeIsolationTests(CandidateScopeTestCase):
    def test_selector_path_overrides_are_isolated_from_ambient_environment(self):
        for key in _SELECTOR_ENV_KEYS:
            self.assertNotIn(key, os.environ)

    def test_import_does_not_perturb_harness_isolation_in_either_order(self):
        runner_root = Path(__file__).resolve().parents[1]
        repo_root = Path(__file__).resolve().parents[2]
        script = textwrap.dedent(
            """
            import os
            import sys
            import unittest
            from unittest import mock

            order, expected_root, alternate_root = sys.argv[1:4]
            selector_env = {
                "OMB_DEFAULT_CATALOG": alternate_root + "/catalog.json",
                "OMB_MODEL_SELECTOR_ROOT": alternate_root + "/model-selector",
                "OMB_DEFAULT_READINESS": alternate_root + "/readiness.json",
                "OMB_DEFAULT_SELECTOR_STATE": alternate_root + "/production.sqlite3",
            }
            host_env = {
                "OMB_VM_CAPACITY": "1",
                "OMB_MAX_CONCURRENT_RUNS": "1",
            }
            ambient = {
                "AGENT_MACHINERY_ROOT": alternate_root,
                **host_env,
                **selector_env,
            }
            with mock.patch.dict(os.environ, ambient, clear=False):
                if order == "config_first":
                    from omb_runner.config import RunnerConfig
                    before = RunnerConfig()
                    assert str(before.model_selector_root) == selector_env["OMB_MODEL_SELECTOR_ROOT"]
                if order == "candidate_first":
                    import test_candidate_scope
                    import test_capacity_policy
                else:
                    import test_capacity_policy
                    import test_candidate_scope
                assert os.environ.get("AGENT_MACHINERY_ROOT") == alternate_root
                for key, value in {**host_env, **selector_env}.items():
                    assert os.environ.get(key) == value, (key, os.environ.get(key))
                # The test context pins this checkout. Importing either test
                # module, or leaving a suite, must restore the caller's root.
                from runner_test_case import _isolated_host_tuning
                import test_verifying_phase2
                with _isolated_host_tuning():
                    assert os.environ.get("AGENT_MACHINERY_ROOT") == expected_root
                    from pathlib import Path
                    from omb_runner.config import RunnerConfig
                    selector = Path(expected_root) / "model-selector"
                    assert RunnerConfig().default_catalog == selector / "config/catalog.local.json"
                    assert RunnerConfig().model_selector_root == selector
                    assert test_verifying_phase2.MODEL_SELECTOR_ROOT == selector
                    explicit = Path(alternate_root) / "custom.json"
                    assert RunnerConfig(default_catalog=explicit).default_catalog == explicit
                assert os.environ.get("AGENT_MACHINERY_ROOT") == alternate_root
                if order == "config_first":
                    assert RunnerConfig() == before
                loader = unittest.TestLoader()
                suite = unittest.TestSuite([
                    loader.loadTestsFromName(
                        "test_capacity_policy.CapacityRecovery."
                        "test_environment_isolated_and_restored"
                    ),
                    loader.loadTestsFromName(
                        "test_candidate_scope.CandidateScopeIsolationTests."
                        "test_selector_path_overrides_are_isolated_from_ambient_environment"
                    ),
                ])
                result = unittest.TextTestRunner(verbosity=0).run(suite)
                if not result.wasSuccessful():
                    raise SystemExit(1)
                assert os.environ.get("AGENT_MACHINERY_ROOT") == alternate_root
                for key, value in {**host_env, **selector_env}.items():
                    assert os.environ.get(key) == value, (key, os.environ.get(key))
            """
        )
        pythonpath = os.pathsep.join(
            [str(runner_root / "src"), str(runner_root / "test")]
        )
        with tempfile.TemporaryDirectory() as tmp:
            alternate_root = str(Path(tmp) / "alternate-hub")
            env = {
                "PATH": os.environ.get("PATH", ""),
                "PYTHONPATH": pythonpath,
                "PYTHONDONTWRITEBYTECODE": "1",
                "HOME": tmp,
            }
            for order in ("candidate_first", "capacity_first", "config_first"):
                with self.subTest(order=order):
                    proc = subprocess.run(
                        [
                            sys.executable, "-B", "-c", script, order,
                            str(repo_root), alternate_root,
                        ],
                        cwd=runner_root,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    self.assertEqual(
                        proc.returncode, 0, proc.stderr or proc.stdout
                    )


if __name__ == "__main__":
    unittest.main()
