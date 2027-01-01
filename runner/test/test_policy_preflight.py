from contextlib import closing, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import shlex
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from runner_test_case import IsolatedRunnerTestCase, _isolated_host_tuning
from unittest.mock import patch

from omb_runner import cli, gui_backends, state_machine, store, verifiers
from omb_runner.adapters import CliResult
from omb_runner.config import RunnerConfig
from omb_runner.preflight import (
    BRANCH_REVIEW_AGGREGATE_ACCEPTANCE,
    BRANCH_REVIEW_TASK_ID,
    finder_results_current,
    review_evidence_lines,
    verifier_scope_id,
    verifier_task,
)


class VerifierTaskTests(unittest.TestCase):
    def test_scope_filters_only_the_current_delivery_outcome(self):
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
                task = {"title": "PR #38", "goal": text, "acceptance": [text]}
                ctx = {
                    "task_snapshot": task, "deliver_mode": True, "deliver_pr": 38,
                    "deliver_base_ref": "main", "merge_candidate": {"candidate_sha": "a" * 40},
                }
                scoped = verifier_task(ctx)
                self.assertEqual(scoped["goal"] == text, not downstream)
                self.assertEqual(text in scoped["acceptance"], not downstream)

    def test_deliver_verifier_does_not_need_its_own_result(self):
        aggregate = "All --stage merge tests and verifiers pass for PR #37 against main"
        task = {"title": "PR #37", "goal": "Deliver the PR", "acceptance": [aggregate, "verify status publishing code"]}
        ctx = {"task_snapshot": task, "deliver_mode": True, "deliver_pr": 37, "deliver_base_ref": "main"}
        self.assertIs(verifier_task(ctx), task)
        ctx["merge_candidate"] = {"candidate_sha": "a" * 40}
        scoped = verifier_task(ctx)
        self.assertNotIn(aggregate, scoped["acceptance"])
        self.assertIn("verify status publishing code", scoped["acceptance"])
        self.assertIn("검수 이후 러너가 수행", scoped["acceptance"][-1])
        self.assertNotEqual(scoped["goal"], task["goal"])
        self.assertEqual(task["acceptance"], [aggregate, "verify status publishing code"])
        ctx["deliver_mode"] = False
        self.assertEqual(verifier_task(ctx), task)
        self.assertIsNot(verifier_task(ctx)["acceptance"], task["acceptance"])

    def test_branch_review_preserves_candidate_goal_and_scopes_cache_identity(self):
        goals = ("상태 게시 코드의 타임아웃 처리", "GUI 리스 정리")
        scopes = []
        for goal in goals:
            task = {
                "task_id": BRANCH_REVIEW_TASK_ID,
                "title": "Branch-wide verification",
                "goal": goal,
                "acceptance": [BRANCH_REVIEW_AGGREGATE_ACCEPTANCE, "check the candidate diff"],
            }
            ctx = {
                "task_snapshot": task,
                "merge_candidate": {"candidate_sha": "a" * 40},
                "review_base_ref": "main",
            }
            scoped = verifier_task(ctx)
            self.assertEqual(scoped["goal"], goal)
            self.assertEqual(task["goal"], goal)
            scopes.append(verifier_scope_id(ctx))
        self.assertEqual(len(set(scopes)), 2)

        deliver_task = {
            "title": "PR #37",
            "goal": "Review timeout handling in status publishing code",
            "acceptance": ["All --stage merge tests and verifiers pass for PR #37 against main"],
        }
        deliver_ctx = {
            "task_snapshot": deliver_task, "deliver_mode": True,
            "deliver_pr": 37, "deliver_base_ref": "main",
            "merge_candidate": {"candidate_sha": "a" * 40},
        }
        self.assertEqual(verifier_task(deliver_ctx)["goal"], deliver_task["goal"])

    def test_branch_review_literals_have_single_owner(self):
        # Task creation (state_machine) and scope projection (preflight) must
        # share the one definition, so renaming the aggregate/task id in the
        # owner cannot silently reintroduce self-verification.
        self.assertIs(state_machine.BRANCH_REVIEW_TASK_ID, BRANCH_REVIEW_TASK_ID)
        self.assertIs(state_machine.BRANCH_REVIEW_AGGREGATE_ACCEPTANCE, BRANCH_REVIEW_AGGREGATE_ACCEPTANCE)
        task = {
            "task_id": BRANCH_REVIEW_TASK_ID,
            "title": "Branch-wide verification",
            "goal": "verify branch",
            "acceptance": [BRANCH_REVIEW_AGGREGATE_ACCEPTANCE, "check the diff"],
        }
        ctx = {"task_snapshot": task, "merge_candidate": {"candidate_sha": "a" * 40}}
        scoped = verifier_task(ctx)
        self.assertNotIn(BRANCH_REVIEW_AGGREGATE_ACCEPTANCE, scoped["acceptance"])
        self.assertIn("check the diff", scoped["acceptance"])

    def test_finder_results_stale_only_when_scope_projection_changed(self):
        task = {
            "task_id": BRANCH_REVIEW_TASK_ID,
            "title": "Branch-wide verification",
            "goal": "verify branch",
            "acceptance": [BRANCH_REVIEW_AGGREGATE_ACCEPTANCE],
        }
        ctx = {"task_snapshot": task, "merge_candidate": {"candidate_sha": "a" * 40}}
        # Unstamped result under a scoped prompt: may predate scoping -> stale.
        self.assertFalse(finder_results_current(ctx, {"finders": {"finder1": {}}}))
        self.assertFalse(finder_results_current(ctx, {"verifier_scope": "old"}))
        self.assertTrue(finder_results_current(ctx, {"verifier_scope": verifier_scope_id(ctx)}))
        # Unscoped task: prompt never changed, legacy unstamped results stay valid.
        plain = {"task_snapshot": {"task_id": "T-1", "goal": "g", "acceptance": ["ok"]},
                 "merge_candidate": {"candidate_sha": "a" * 40}}
        self.assertTrue(finder_results_current(plain, {"finders": {"finder1": {}}}))
        # No merge candidate: no projection at all.
        self.assertTrue(finder_results_current({"task_snapshot": task}, {}))

    def test_scope_fingerprint_encodes_lone_surrogates_like_shared_utf8_helper(self):
        task = {
            "task_id": BRANCH_REVIEW_TASK_ID,
            "title": "Branch-wide verification",
            "goal": "verify branch",
            "acceptance": [BRANCH_REVIEW_AGGREGATE_ACCEPTANCE, "check surrogate \ud800"],
        }
        ctx = {"task_snapshot": task, "merge_candidate": {"candidate_sha": "a" * 40}}
        safe = {"task_snapshot": {**task, "acceptance": [BRANCH_REVIEW_AGGREGATE_ACCEPTANCE, "check surrogate ?"]},
                "merge_candidate": {"candidate_sha": "a" * 40}}
        scope = verifier_scope_id(ctx)
        self.assertRegex(scope, r"^[a-f0-9]{64}$")
        self.assertEqual(scope, verifier_scope_id(safe))


class PolicyPreflightTests(IsolatedRunnerTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.state = self.root / "state"
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Runner Tests")
        self.git("config", "user.email", "tests@example.com")
        source = self.repo / "code.py"
        source.write_text("value = 1\n", encoding="utf-8")
        self.git("add", "code.py")
        self.git("commit", "-qm", "Initial")
        self.git("checkout", "-qb", "feature")
        source.write_text("value = 2\n", encoding="utf-8")
        self.git("commit", "-qam", "Change code")
        self.catalog = self.root / "catalog.json"
        self.catalog.write_text(json.dumps({"profiles": [{
            "id": "test-profile", "executor": "codex", "model": "test",
            "effort": "high", "quota_group": "test", "environment": "local",
            "availability": "available", "tools": ["repository", "shell"],
        }]}), encoding="utf-8")
        status = patch.object(state_machine.integrations, "repo_status", side_effect=self.repo_status)
        status.start()
        self.addCleanup(status.stop)
        # Omit readiness resolution so only the test fixture catalog is used.
        selector = patch.object(
            state_machine, "_resolve_selector_paths",
            return_value=(str(self.catalog), None, str(self.root / "selector.db")),
        )
        selector.start()
        self.addCleanup(selector.stop)

    def git(self, *args):
        return subprocess.run(
            ["git", "--no-optional-locks", *args],
            cwd=self.repo, check=True, capture_output=True, text=True,
        ).stdout.strip()

    def repo_status(self, config, repo, **kwargs):
        self.assertEqual(Path(repo).resolve(), self.repo.resolve())
        return 0, {"status": "ok", "result": {
            "head": self.git("rev-parse", "HEAD"),
            "dirty": bool(self.git("status", "--porcelain")),
            "changes": [],
        }}, ""

    def set_policy(self, *, pr_commands=(), slice_policy=None):
        profile = self.state / "repo-profiles" / "repo.json"
        profile.parent.mkdir(parents=True, exist_ok=True)
        profile.write_text(json.dumps({
            "branch_base_ref": "main",
            "verification_policy": {
                "version": 1,
                "merge_review_profile": "test-profile",
                "stages": {
                    "slice": slice_policy or {},
                    "pr": {"test_commands": list(pr_commands)},
                    "merge": {"test_commands": ["true"]},
                },
            },
        }), encoding="utf-8")

    def review(self, *args, now_fn=time.time):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            status = cli.main([
                "--state-dir", str(self.state), "review",
                "--repo", str(self.repo), "--stage", "pr", *args,
            ], now_fn=now_fn)
        return status, json.loads(stdout.getvalue())

    def test_merge_review_goal_keeps_runner_owned_outcomes_out_of_gui_design_acceptance(self):
        self.git("switch", "main")
        (self.repo / ".omb-runner.json").write_text(json.dumps({
            "branch_base_ref": "main",
            "verification_policy": {
                "version": 1,
                "merge_review_profile": "test-profile",
                "stages": {
                    "slice": {},
                    "pr": {},
                    "merge": {"test_commands": ["true"], "verifiers": [
                        {"role": "gui-design-reviewer", "strategy": "gui-design", "profile": "test-profile", "required": False},
                    ]},
                },
            },
        }), encoding="utf-8")
        self.git("add", ".omb-runner.json")
        self.git("commit", "-qm", "Configure optional local GUI design review")
        base = self.git("rev-parse", "HEAD")
        self.git("switch", "feature")
        self.git("rebase", "main")
        candidate = self.git("rev-parse", "HEAD")
        prompts = []
        backend = SimpleNamespace(
            name="fake",
            prepare_session=lambda *a, artifacts_dir, **k: SimpleNamespace(
                env_overrides=(("OMB_GUI_ARTIFACTS_DIR", str(artifacts_dir)),),
                audit_log_path=self.root / "audit",
            ),
            build_tool_instructions=lambda *a, **k: "Use the mock screen.",
            audit_trace=lambda session: SimpleNamespace(policy_violations=(), total_calls=1),
        )

        def fake_cli(request, config):
            evidence = ["code.py: verified callers directly"]
            role = "code-reviewer"
            if request.step_name == "verify:gui-design-reviewer":
                role = "gui-design-reviewer"
                prompts.append(request.prompt)
                capture = Path(dict(request.env_overrides)["OMB_GUI_ARTIFACTS_DIR"]) / "mock-window.png"
                capture.write_bytes(b"mock screen")
                evidence = [str(capture)]
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None, stderr_log_path=None,
                error_detail=None, retry_after_sec=None,
                structured_output={
                    "role": role, "verdict": "pass", "checked_sha": candidate,
                    "findings": [], "unverified_items": [], "evidence": evidence, "next_action": None,
                },
            )

        goal = "Confirm this run published the omb-runner/merge status."
        stdout = io.StringIO()
        with redirect_stdout(stdout), patch.object(
            gui_backends, "resolve_gui_backend", return_value=(backend, None, None),
        ), patch.object(verifiers, "run_cli", side_effect=fake_cli):
            status = cli.main([
                "--state-dir", str(self.state), "review", "--repo", str(self.repo),
                "--stage", "merge", "--base", base, "--candidate-sha", candidate, "--goal", goal,
            ])
        summary = json.loads(stdout.getvalue())
        self.assertEqual(status, 0, summary)
        self.assertEqual(summary["verification_results"]["gui-design-reviewer"]["verdict"], "pass")
        self.assertEqual(len(prompts), 1)
        self.assertNotIn(goal, prompts[0])
        self.assertIn(f"Verify the candidate diff against {base}", prompts[0])
        self.assertIn("이번 실행의 최종 게이트 판정, omb-runner/merge 상태 게시와 PR 병합은 검수 이후 러너가 수행", prompts[0])
        self.assertIn("실제 필수 검증 누락은 unverified_items에 남긴다", prompts[0])
        self.assertIn("변경된 코드가 이 단계를 구현한다면 그 동작과 테스트는 검토한다", prompts[0])
        self.assertNotIn(BRANCH_REVIEW_AGGREGATE_ACCEPTANCE, prompts[0])
        with closing(store.connect(self.state / "runner.sqlite3")) as conn:
            stored = store.load_run(conn, summary["run_id"])
        self.assertEqual(stored["context"]["task_snapshot"]["goal"], goal)

    def test_review_without_policy_checks_matching_invariants_before_finders(self):
        profiles = self.state / "repo-profiles"
        profiles.mkdir(parents=True)
        candidate = self.git("rev-parse", "HEAD")
        (self.repo / "preflight_fixture.py").write_text("value = 1\n")
        for name, path, command, expected_checks, expected_models in (
            ("failure", "code.py", "false", 1, 0),
            ("pass", "code.py", f'{shlex.quote(sys.executable)} -c "import preflight_fixture"', 1, 2),
            ("unmatched", "other.py", "false", 0, 2),
            ("profile-changed", "code.py", "true", 2, 2),
        ):
            with self.subTest(name=name):
                profile_path = profiles / "repo.json"
                rule = {
                    "name": "check-code", "when_paths": [path], "commands": [command],
                    "scope": "gating", "enforcement": "block",
                }
                profile_path.write_text(json.dumps({"invariant_rules": [rule]}))
                response = CliResult(
                    status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                    stderr_log_path=None, error_detail=None, retry_after_sec=None,
                    structured_output={"role": "finder", "verdict": "pass", "findings": [],
                                       "checked_sha": candidate, "evidence": ["code.py"],
                                       "unverified_items": [], "next_action": None},
                )
                def review_model(request, config):
                    if name == "profile-changed":
                        profile_path.write_text(json.dumps({
                            "invariant_rules": [dict(rule, commands=["false"])],
                        }))
                    return response

                with patch.object(verifiers, "run_cli", side_effect=review_model) as model, patch.object(
                    state_machine.integrations, "run_verification_command",
                    wraps=state_machine.integrations.run_verification_command,
                ) as check, redirect_stdout(io.StringIO()) as stdout:
                    rc = cli.main(["--state-dir", str(self.state), "review", "--repo", str(self.repo),
                                   "--base", "main", "--run-id", name, "--verify-deep-code"])
                result = json.loads(stdout.getvalue())
                self.assertEqual(rc, int(name in ("failure", "profile-changed")), result)
                self.assertEqual(check.call_count, expected_checks)
                self.assertEqual(model.call_count, expected_models)
                if name == "pass":
                    for call in model.call_args_list:
                        self.assertIn("policy-invariant-1-0.log", call.args[0].prompt)

    def test_writable_verifier_rechecks_ignored_input_without_policy(self):
        self.assert_writable_verifier_rechecks_ignored_input("standard")

    def test_gui_build_rechecks_ignored_input_without_policy(self):
        self.assert_writable_verifier_rechecks_ignored_input("gui-background")

    def assert_writable_verifier_rechecks_ignored_input(self, strategy):
        (self.repo / ".git" / "info" / "exclude").write_text("generated.txt\n")
        (self.repo / "generated.txt").write_text("old input\n")
        profiles = self.state / "repo-profiles"
        profiles.mkdir(parents=True)
        (profiles / "repo.json").write_text(json.dumps({"invariant_rules": [{
            "name": "check-code", "when_paths": ["code.py"], "commands": ["cat generated.txt"],
            "scope": "gating", "enforcement": "block",
        }]}))
        spec = self.root / "writable.json"
        spec.write_text(json.dumps([{
            "role": "code-tester", "read_only": False, "profile": "test-profile", "strategy": strategy,
        }]))
        candidate = self.git("rev-parse", "HEAD")

        def review_model(request, config):
            (self.repo / "generated.txt").write_text("new input\n")
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={"role": "code-tester", "verdict": "pass", "findings": [],
                                   "checked_sha": candidate, "evidence": ["code.py"],
                                   "unverified_items": [], "next_action": None},
            )

        def gui_verifier(conn, config, run, ctx, spec, **kwargs):
            result = review_model(None, config)
            ctx["verification_results"][spec["role"]] = result.structured_output
            return [], "done", None

        with patch.object(state_machine, "run_cli", side_effect=review_model) as model, patch.object(
            verifiers, "run_specialized_verifier", side_effect=gui_verifier,
        ) as gui, patch.object(
            state_machine.integrations, "run_verification_command",
            wraps=state_machine.integrations.run_verification_command,
        ) as check, redirect_stdout(io.StringIO()) as stdout:
            rc = cli.main(["--state-dir", str(self.state), "review", "--repo", str(self.repo),
                           "--base", "main", "--verify-spec", str(spec)])
        result = json.loads(stdout.getvalue())
        self.assertEqual(rc, 0, result)
        self.assertEqual(model.call_count, int(strategy == "standard"))
        self.assertEqual(gui.call_count, int(strategy == "gui-background"))
        self.assertEqual(check.call_count, 2)
        evidence, = result["gate_summary"]["checks"]["repo_invariants"]
        self.assertEqual(Path(evidence["log_path"]).read_text().strip(), "new input")

    def test_task_command_without_policy_blocks_before_review(self):
        head = self.git("rev-parse", "HEAD")
        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        context = {
            "task_snapshot": {"verification": ["exit 7"], "write_paths": ["code.py"]},
            "verification_roles": ["code-reviewer"],
        }
        with closing(store.connect(config.db_path)) as conn:
            run = store.create_run(conn, run_id="plan-only", plan_id="p", task_id="t",
                                   repo_root=str(self.repo), base_sha=head, context=context,
                                   max_retries=0, now=1)
            for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
                run = store.commit_step(conn, run["run_id"], next_state=state, reason="fixture",
                                        current_sha=head, context=context, now=1)
            with patch.object(state_machine, "run_cli", side_effect=AssertionError("model invoked")):
                run = state_machine._handle_verifying(conn, config, run, lambda: 2)
        self.assertEqual(run["state"], "GATING")
        failure, = run["context"]["verification_preflight"]["failures"]
        self.assertEqual((failure["command"], failure["exit_code"]), ("exit 7", 7))

    def test_preview_policy_does_not_touch_state_dir(self):
        policy = {
            "branch_base_ref": "main",
            "verification_policy": {
                "version": 1, "merge_review_profile": "test-profile",
                "stages": {
                    "slice": {}, "pr": {"test_commands": ["true"]},
                    "merge": {"test_commands": ["true"]},
                },
            },
        }
        (self.repo / ".omb-runner.json").write_text(json.dumps(policy))
        fresh = self.root / "fresh-state"
        out = io.StringIO()
        with redirect_stdout(out):
            rc = cli.main(["--state-dir", str(fresh), "review", "--repo",
                           str(self.repo), "--preview-policy"], now_fn=time.time)
        self.assertEqual(rc, 0, out.getvalue())
        self.assertFalse(fresh.exists())
        readonly = self.root / "readonly-state"
        readonly.mkdir(mode=0o500)
        try:
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli.main(["--state-dir", str(readonly), "review", "--repo",
                               str(self.repo), "--preview-policy"], now_fn=time.time)
            self.assertEqual(rc, 0, out.getvalue())
            self.assertEqual(list(readonly.iterdir()), [])
        finally:
            readonly.chmod(0o700)

    def test_legacy_preflight_fingerprint_is_refreshed_not_blocked(self):
        head = self.git("rev-parse", "HEAD")
        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        legacy = {
            "base_sha": head, "candidate_sha": head, "dirty": False,
            "fingerprint": "legacy-format-hash", "results": [], "failures": [],
            "invariant_results": [], "warnings": [],
        }
        ctx = {
            "task_snapshot": {"verification": ["true"], "write_paths": []},
            "verification_roles": [], "verification_specs": [],
            "verification_preflight": dict(legacy),
        }
        with closing(store.connect(cfg.db_path)) as conn:
            run = store.create_run(
                conn, run_id="legacy-verify", plan_id="p", task_id="t",
                repo_root=str(self.repo), base_sha=head, context=ctx,
                max_retries=0, now=1,
            )
            for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
                run = store.commit_step(conn, run["run_id"], next_state=state,
                                        reason="fixture", current_sha=head,
                                        context=ctx, now=1)
            with patch.object(state_machine.integrations, "run_verification_command",
                              wraps=state_machine.integrations.run_verification_command) as command:
                run = state_machine._handle_verifying(conn, cfg, run, lambda: 2)
            self.assertNotEqual(run["state"], "BLOCKED")
            self.assertIn("verification_preflight", run["context"])
            self.assertEqual(
                run["context"]["verification_preflight"].get("snapshot_version"),
                state_machine.integrations.POLICY_SNAPSHOT_VERSION,
            )
            self.assertGreaterEqual(command.call_count, 1)
            # Legacy evidence reaching GATING is ignored and refreshed by rerunning
            # the gate checks instead of failing policy_candidate_changed.
            gate_ctx = {
                "task_snapshot": {"verification": ["true"], "write_paths": []},
                "verification_roles": [], "verification_specs": [],
                "review_only": True,
                "verification_preflight": dict(legacy, candidate_sha=head),
            }
            gate_run = store.create_run(
                conn, run_id="legacy-gate", plan_id="p", task_id="t",
                repo_root=str(self.repo), base_sha=head, context=gate_ctx,
                max_retries=0, now=1, authorized=True,
            )
            for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING",
                          "VERIFYING", "GATING"):
                gate_run = store.commit_step(conn, gate_run["run_id"], next_state=state,
                                             reason="fixture", current_sha=head,
                                             context=gate_ctx, now=1)
            gate_run = state_machine._handle_gating(conn, cfg, gate_run, lambda: 2)
            self.assertEqual(gate_run["state"], "DONE", gate_run["context"].get("gate_summary"))
            self.assertTrue(gate_run["context"]["gate_summary"]["passed"])

    def test_legacy_preflight_mismatch_reruns_required_verifiers_on_resume(self):
        head = self.git("rev-parse", "HEAD")
        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        # Dirty the working tree with the same HEAD to simulate post-preflight edits.
        (self.repo / "code.py").write_text("value = 999\n", encoding="utf-8")
        legacy = {
            "base_sha": head, "candidate_sha": head, "dirty": False,
            "fingerprint": "legacy-format-hash", "results": [], "failures": [],
            "invariant_results": [], "warnings": [],
        }
        stale_pass = {
            "role": "code-reviewer", "verdict": "pass", "findings": [],
            "checked_sha": head, "evidence": ["stale"], "unverified_items": [],
            "next_action": None,
        }
        verifier_spec = {
            "role": "code-reviewer", "strategy": "standard", "read_only": True,
            "resources": [], "profile": "test-profile", "required": True,
        }
        fresh_result = CliResult(
            status="ok", exit_code=0, session_id=None, stdout_log_path=None,
            stderr_log_path=None, error_detail=None, retry_after_sec=None,
            structured_output=dict(stale_pass, evidence=["fresh"]),
        )
        for resume_state in ("VERIFYING", "GATING"):
            with self.subTest(resume_state=resume_state):
                run_id = f"legacy-stale-verifier-{resume_state.lower()}"
                ctx = {
                    "task_snapshot": {
                        "goal": "verify stale evidence refresh",
                        "acceptance": ["fresh review passes"],
                        "verification": ["true"],
                        "write_paths": ["code.py"],
                    },
                    "candidates": [{
                        "id": "test-profile", "executor": "codex", "model": "test",
                        "effort": "high", "quota_group": "test", "environment": "local",
                    }],
                    "verification_roles": ["code-reviewer"],
                    "verification_specs": [verifier_spec],
                    "verification_results": {"code-reviewer": dict(stale_pass)},
                    "work_item_role_checkouts": {"code-reviewer": head},
                    "review_only": True,
                    "verification_preflight": dict(legacy),
                }
                with closing(store.connect(cfg.db_path)) as conn:
                    store.create_run(
                        conn, run_id=run_id, plan_id="p", task_id="t",
                        repo_root=str(self.repo), base_sha=head, context=ctx,
                        max_retries=0, now=1, authorized=True,
                    )
                    states = ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING")
                    if resume_state == "GATING":
                        states = (*states, "GATING")
                    for st in states:
                        store.commit_step(conn, run_id, next_state=st, reason="fixture",
                                          current_sha=head, context=ctx, now=1)
                    with patch.object(state_machine, "run_cli", return_value=fresh_result) as model:
                        summary = state_machine.drive(conn, cfg, run_id, now_fn=lambda: 2)
                self.assertEqual(summary["state"], "DONE", summary)
                self.assertEqual(model.call_count, 1)
                self.assertEqual(summary["verification_results"]["code-reviewer"]["evidence"], ["fresh"])

    def test_preflight_refresh_invalidates_deep_review_finder_substeps(self):
        head = self.git("rev-parse", "HEAD")
        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        (self.repo / "code.py").write_text("value = 999\n", encoding="utf-8")
        legacy = {
            "base_sha": head, "candidate_sha": head, "dirty": False,
            "fingerprint": "legacy-format-hash", "results": [], "failures": [],
            "invariant_results": [], "warnings": [],
        }
        stale_finder = {
            "verdict": "pass", "findings": [], "checked_sha": head,
            "evidence": ["stale-finder"], "unverified_items": [], "next_action": None,
        }
        stale_result = {
            "role": "code-reviewer", "verdict": "pass", "findings": [],
            "checked_sha": head, "evidence": ["stale-finder"], "unverified_items": [],
            "next_action": None,
        }
        verifier_spec = {
            "role": "code-reviewer", "strategy": "code-review-deep",
            "read_only": True, "resources": [], "profile": "test-profile",
            "required": True, "use_jscpd": False,
        }
        fresh_result = CliResult(
            status="ok", exit_code=0, session_id=None, stdout_log_path=None,
            stderr_log_path=None, error_detail=None, retry_after_sec=None,
            structured_output={
                "role": "code-reviewer", "verdict": "pass", "findings": [],
                "checked_sha": head, "evidence": ["fresh-finder"],
                "unverified_items": [], "next_action": None,
            },
        )
        ctx = {
            "task_snapshot": {
                "goal": "verify stale finder invalidation",
                "acceptance": ["fresh finders run after refresh"],
                "verification": ["true"],
                "write_paths": ["code.py"],
            },
            "candidates": [{
                "id": "test-profile", "executor": "codex", "model": "test",
                "effort": "high", "quota_group": "test", "environment": "local",
            }],
            "verification_roles": ["code-reviewer"],
            "verification_specs": [verifier_spec],
            "verification_results": {"code-reviewer": dict(stale_result)},
            "verifier_substeps": {"code-reviewer": {
                "finders": {"finder1": dict(stale_finder), "finder2": dict(stale_finder)},
            }},
            "review_only": True,
            "verification_preflight": dict(legacy),
        }
        with closing(store.connect(cfg.db_path)) as conn:
            store.create_run(
                conn, run_id="legacy-stale-finders", plan_id="p", task_id="t",
                repo_root=str(self.repo), base_sha=head, context=ctx,
                max_retries=0, now=1, authorized=True,
            )
            for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
                store.commit_step(conn, "legacy-stale-finders", next_state=st, reason="fixture",
                                  current_sha=head, context=ctx, now=1)
            with patch.object(verifiers, "run_cli", return_value=fresh_result) as model:
                summary = state_machine.drive(conn, cfg, "legacy-stale-finders", now_fn=lambda: 2)
        self.assertEqual(summary["state"], "DONE", summary)
        self.assertEqual(model.call_count, 2)
        self.assertEqual(summary["verification_results"]["code-reviewer"]["evidence"][0], "fresh-finder")

    def test_hidden_assume_unchanged_and_skip_worktree_paths_are_visible(self):
        from omb_runner import spec_successors
        (self.repo / "hidden.py").write_text("v1\n", encoding="utf-8")
        (self.repo / "skipped.py").write_text("v1\n", encoding="utf-8")
        self.git("add", "hidden.py", "skipped.py")
        self.git("commit", "-qm", "track hidden files")
        head = self.git("rev-parse", "HEAD")
        (self.repo / "hidden.py").write_text("v2\n", encoding="utf-8")
        (self.repo / "skipped.py").write_text("v2\n", encoding="utf-8")
        self.git("update-index", "--assume-unchanged", "hidden.py")
        self.git("update-index", "--skip-worktree", "skipped.py")
        policy_paths = state_machine._policy_paths(str(self.repo), head)
        self.assertIn("hidden.py", policy_paths or [])
        self.assertIn("skipped.py", policy_paths or [])
        self.assertTrue({"hidden.py", "skipped.py"} <= set(spec_successors.modified_paths(self.repo, head)))
        self.assertTrue({"hidden.py", "skipped.py"} <= set(
            state_machine._git_modified_or_deleted_paths(str(self.repo), head)))
        profiles = self.state / "repo-profiles"
        profiles.mkdir(parents=True)
        (profiles / "repo.json").write_text(json.dumps({"invariant_rules": [{
            "name": "hidden-check", "when_paths": ["hidden.py"],
            "commands": ["false"], "scope": "gating", "enforcement": "block",
        }]}), encoding="utf-8")
        cfg = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        ctx = {
            "task_snapshot": {
                "goal": "hidden visibility", "acceptance": ["hidden path checked"],
                "verification": [], "write_paths": [],
            },
            "verification_roles": [], "verification_specs": [],
        }
        with closing(store.connect(cfg.db_path)) as conn:
            run = store.create_run(
                conn, run_id="hidden-visibility", plan_id="p", task_id="t",
                repo_root=str(self.repo), base_sha=head, context=ctx,
                max_retries=0, now=1,
            )
            for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
                run = store.commit_step(
                    conn, "hidden-visibility", next_state=st, reason="fixture",
                    current_sha=head, context=ctx, now=1,
                )
            updated = state_machine._verification_preflight(
                conn, cfg, run, run["context"], lambda: 2,
            )
        self.assertIsNotNone(updated)
        preflight = updated["context"]["verification_preflight"]
        self.assertTrue(any(f.get("gate") == "repo_invariants" for f in preflight["failures"]))
        self.assertEqual(len(preflight["invariant_rules"]), 1)

    def test_merge_checkout_integrity_checks_actual_tree_and_sparse_omission(self):
        (self.repo / "extra.py").write_text("value = 1\n", encoding="utf-8")
        (self.repo / "script.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        os.chmod(self.repo / "script.sh", 0o755)
        self.git("add", "extra.py", "script.sh")
        self.git("commit", "-qm", "add integrity fixtures")
        head = self.git("rev-parse", "HEAD")
        self.assertTrue(state_machine._check_merge_checkout(str(self.repo), head))
        # A hidden worktree edit must be rejected even though git status is empty.
        (self.repo / "extra.py").write_text("tampered\n", encoding="utf-8")
        self.git("update-index", "--assume-unchanged", "extra.py")
        self.assertEqual(self.git("status", "--porcelain=v1", "--untracked-files=all"), "")
        self.assertFalse(state_machine._check_merge_checkout(str(self.repo), head))
        self.git("update-index", "--no-assume-unchanged", "extra.py")
        self.git("checkout", "--", "extra.py")
        # Actual executable bits must match the commit even if Git's worktree
        # mode tracking is disabled.
        self.git("config", "core.fileMode", "false")
        os.chmod(self.repo / "script.sh", 0o644)
        self.assertEqual(self.git("status", "--porcelain=v1", "--untracked-files=all"), "")
        self.assertFalse(state_machine._check_merge_checkout(str(self.repo), head))
        self.git("config", "core.fileMode", "true")
        os.chmod(self.repo / "script.sh", 0o755)
        self.assertTrue(state_machine._check_merge_checkout(str(self.repo), head))
        # Sparse omission is rejected; the same tree with the file restored is
        # a complete checkout and remains valid.
        self.git("config", "core.sparseCheckout", "true")
        (self.repo / ".git" / "info" / "sparse-checkout").write_text("/code.py\n", encoding="utf-8")
        self.git("update-index", "--skip-worktree", "extra.py")
        (self.repo / "extra.py").unlink()
        self.assertEqual(self.git("status", "--porcelain=v1", "--untracked-files=all"), "")
        self.assertFalse(state_machine._check_merge_checkout(str(self.repo), head))
        (self.repo / "extra.py").write_text("value = 1\n", encoding="utf-8")
        self.assertTrue(state_machine._check_merge_checkout(str(self.repo), head))

    def test_merge_checkout_accepts_clean_eol_filtered_checkout(self):
        (self.repo / ".gitattributes").write_text("*.txt text=auto eol=crlf\n", encoding="utf-8")
        (self.repo / "note.txt").write_text("line1\nline2\n", encoding="utf-8")
        self.git("add", ".gitattributes", "note.txt")
        self.git("commit", "-qm", "crlf attributes")
        head = self.git("rev-parse", "HEAD")
        (self.repo / "note.txt").unlink()
        self.git("checkout", "--", "note.txt")
        self.assertEqual((self.repo / "note.txt").read_bytes(), b"line1\r\nline2\r\n")
        self.assertEqual(self.git("status", "--porcelain=v1", "--untracked-files=all"), "")
        self.assertTrue(state_machine._check_merge_checkout(str(self.repo), head))

    def test_incomplete_preflight_does_not_start_finders_on_resume(self):
        class StopAfterPreflight(Exception):
            pass

        verify = state_machine.HANDLERS["VERIFYING"]

        def stop(conn, config, run, now_fn):
            if run["context"].get("verification_preflight"):
                raise StopAfterPreflight()
            return verify(conn, config, run, now_fn)

        self.set_policy(pr_commands=["true"])
        path = self.state / "repo-profiles" / "repo.json"
        profile = json.loads(path.read_text())
        profile["invariant_rules"] = [{
            "name": "source-rule", "when_paths": ["code.py"], "commands": ["true"],
            "scope": "gating", "enforcement": "block",
        }]
        path.write_text(json.dumps(profile))
        for field in ("results", "invariant_results"):
            run_id = f"missing-{field}"
            with self.subTest(field=field), patch.object(
                verifiers, "run_cli", side_effect=AssertionError("incomplete preflight"),
            ) as model:
                with patch.dict(state_machine.HANDLERS, VERIFYING=stop), self.assertRaises(StopAfterPreflight):
                    self.review("--run-id", run_id, "--verify-deep-code", "--profile", "test-profile")
                with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                    ctx = store.load_run(conn, run_id)["context"]
                    rows = ctx["verification_preflight"][field]
                    self.assertEqual(len(rows), 1)
                    rows.clear()
                    conn.execute("UPDATE runs SET context_json=? WHERE run_id=?", (json.dumps(ctx), run_id))
                with redirect_stdout(io.StringIO()) as out:
                    rc = cli.main(["--state-dir", str(self.state), "resume", "--run-id", run_id])
                model.assert_not_called()
                self.assertEqual((rc, json.loads(out.getvalue())["state"]), (1, "BLOCKED"))

    def test_resuming_gating_requires_all_blocking_invariant_results(self):
        class StopBeforeGate(Exception):
            pass

        def stop(*args):
            raise StopBeforeGate()

        self.set_policy(pr_commands=["true"])
        path = self.state / "repo-profiles" / "repo.json"
        profile = json.loads(path.read_text())
        for case in ("failed", "missing", "duplicate", "order", "rule", "timeout", "warn"):
            with self.subTest(case=case):
                run_id = f"invariant-{case}"
                profile["invariant_rules"] = [{
                    "name": "source-rule", "when_paths": ["code.py"], "commands": ["true", "exit 23"],
                    "scope": "gating", "enforcement": "warn" if case == "warn" else "block",
                }]
                path.write_text(json.dumps(profile))
                with patch.dict(state_machine.HANDLERS, GATING=stop), self.assertRaises(StopBeforeGate):
                    self.review("--run-id", run_id)

                with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                    run = store.load_run(conn, run_id)
                    self.assertEqual(run["state"], "GATING")
                    ctx = run["context"]
                    evidence = ctx["verification_preflight"]
                    rows = evidence["invariant_results"]
                    self.assertEqual([r["exit_code"] for r in rows], [0, 23])
                    if case != "warn":
                        self.assertTrue(evidence["failures"])
                        evidence["failures"] = []
                        if case not in ("failed", "missing"):
                            rows[-1]["exit_code"] = 0
                        if case == "missing":
                            rows.pop()
                        elif case == "duplicate":
                            rows.append(dict(rows[-1]))
                        elif case == "order":
                            rows.reverse()
                        elif case == "rule":
                            rows[-1]["rule"] = "other-rule"
                        elif case == "timeout":
                            rows[-1]["timed_out"] = True
                        conn.execute("UPDATE runs SET context_json=? WHERE run_id=?", (json.dumps(ctx), run_id))

                with redirect_stdout(io.StringIO()) as out, patch.object(
                    state_machine.integrations, "run_verification_command", side_effect=AssertionError("replayed"),
                ):
                    rc = cli.main(["--state-dir", str(self.state), "resume", "--run-id", run_id])
                result = json.loads(out.getvalue())
                if case == "warn":
                    self.assertEqual((rc, result["state"]), (0, "DONE"))
                    self.assertIn(23, [w.get("exit_code") for w in result["gate_summary"]["warnings"]])
                else:
                    self.assertEqual((rc, result["state"]), (1, "BLOCKED"))
                    with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                        saved = store.load_run(conn, run_id)["context"]
                    self.assertEqual(saved["verification_preflight"], evidence)
                    self.assertIn("invariant_results:command_mismatch", saved["checkpoint_evidence_errors"][0])

    def test_resuming_gating_validates_required_stage_evidence(self):
        class InterruptedBeforeGate(Exception):
            pass

        def interrupt_gating(*args):
            raise InterruptedBeforeGate()

        for evidence_state, expect_pass in (("legacy-failed", False), ("missing", False), ("partial", False),
                                            ("partial-plan", False), ("legacy-passed", True), ("current", True)):
            with self.subTest(evidence=evidence_state):
                required = "echo required-stage" if expect_pass else "exit 23"
                self.set_policy(pr_commands=[required])
                run_id = f"required-stage-{evidence_state}"
                with patch.dict(state_machine.HANDLERS, {"GATING": interrupt_gating}):
                    with self.assertRaises(InterruptedBeforeGate):
                        self.review("--run-id", run_id, "--test-cmd", "true")

                with closing(store.connect(self.state / "runner.sqlite3")) as conn:
                    run = store.load_run(conn, run_id)
                    self.assertEqual(run["state"], "GATING")
                    context = run["context"]
                    self.assertEqual(context["task_snapshot"]["verification"], ["true"])
                    evidence = context["verification_preflight"]
                    stage_result, = [check for check in evidence["results"] if check["command"] == required]
                    self.assertEqual(stage_result["exit_code"], 0 if expect_pass else 23)
                    if evidence_state.startswith("legacy"):
                        evidence.pop("snapshot_version")
                        evidence["fingerprint"] = "0" * 64
                    elif evidence_state == "missing":
                        del context["verification_preflight"]
                    elif evidence_state in ("partial", "partial-plan"):
                        evidence["failures"] = []
                        evidence["results"].remove(stage_result)
                        if evidence_state == "partial-plan":
                            context["verification_plan"]["test_commands"] = []
                    conn.execute("UPDATE runs SET context_json=? WHERE run_id=?",
                                 (json.dumps(context), run_id))

                # Open a fresh connection through the resume CLI, as after an interruption.
                with (
                    redirect_stdout(io.StringIO()) as stdout,
                    patch.object(
                        state_machine.integrations, "run_verification_command",
                        wraps=state_machine.integrations.run_verification_command,
                    ) as run_command,
                ):
                    rc = cli.main(["--state-dir", str(self.state), "resume", "--run-id", run_id])
                result = json.loads(stdout.getvalue())
                expected = "DONE" if expect_pass else "BLOCKED"
                self.assertEqual((rc, result["state"]), (int(not expect_pass), expected), result)
                gate = result["gate_summary"]
                self.assertEqual(gate["passed"], expect_pass)
                if expect_pass:
                    self.assertIn(required, [check["command"] for check in gate["checks"]["verification"]])
                    replayed = [call.args[0] for call in run_command.call_args_list]
                    self.assertEqual(replayed, ["true", required] if evidence_state == "legacy-passed" else [])
                elif evidence_state == "legacy-failed":
                    self.assertTrue(any(
                        failure.get("command") == required and failure.get("exit_code") == 23
                        for failure in gate["failures"]
                    ), gate)

    def test_failed_policy_command_blocks_before_required_model_verification(self):
        self.set_policy(pr_commands=["false"])
        verify_spec = self.root / "verify.json"
        verify_spec.write_text(json.dumps([{
            "role": "code-reviewer", "strategy": "code-review-deep",
            "profile": "test-profile", "required": True,
        }]), encoding="utf-8")
        with patch.object(state_machine, "run_cli", side_effect=AssertionError("called model")), patch.object(
            verifiers, "run_cli", side_effect=AssertionError("called verifier model"),
        ), patch.object(
            state_machine.integrations, "run_verification_command",
            wraps=state_machine.integrations.run_verification_command,
        ) as run_command:
            rc, result = self.review("--verify-spec", str(verify_spec))
        self.assertEqual(rc, 1, result)
        self.assertEqual(result["state"], "BLOCKED")
        run_command.assert_called_once()
        self.assertEqual(run_command.call_args.args[0], "false")
        self.assertFalse(result["gate_summary"]["passed"])

    def test_passing_policy_command_runs_once_and_persists_evidence(self):
        self.set_policy(pr_commands=["echo matched-pr"])
        with patch.object(state_machine, "run_cli", side_effect=AssertionError("called model")), patch.object(
            state_machine.integrations, "run_verification_command",
            wraps=state_machine.integrations.run_verification_command,
        ) as run_command:
            rc, result = self.review()
        self.assertEqual(rc, 0, result)
        self.assertEqual(result["state"], "DONE")
        run_command.assert_called_once()
        evidence, = result["gate_summary"]["checks"]["verification"]
        self.assertEqual(evidence["command"], "echo matched-pr")
        self.assertEqual(evidence["exit_code"], 0)
        self.assertIn("matched-pr", Path(evidence["log_path"]).read_text(encoding="utf-8"))

    def use_local_routes(self):
        source = Path(__file__).resolve().parents[2] / "model-selector/config/catalog.local.json"
        catalog = json.loads(source.read_text())
        for profile in catalog["profiles"]:
            profile["availability"] = "available"
        self.catalog.write_text(json.dumps(catalog))

    def test_escalation_keeps_paid_fallback_last_and_reuses_eligible_reviewers(self):
        self.use_local_routes()
        by_id = {p["id"]: p for p in json.loads(self.catalog.read_text())["profiles"]}
        eco, neon, paid, sol = (by_id[k] for k in (
            "opencode-deepseek-eco", "agy-neon-xhigh", "opencode-openai-sol", "codex-sol-62-deep"))
        spec = {"role": "code-reviewer", "selection": {}}
        response = {"candidates": [sol, eco]}
        ctx = {"catalog_path": str(self.catalog), "candidates": [eco, neon, paid],
               "task_snapshot": {"acceptance": ["review the candidate"]},
               "last_exec_profile_id": eco["id"], "verifier_selections": {"code-reviewer": response}}
        pinned = dict(ctx, selector_input={"requested_profile": eco["id"]})
        self.assertIsNone(state_machine._escalate_exec_candidates(pinned))
        self.assertEqual(pinned["candidates"], [eco, neon, paid])
        for retry in (1, 2):
            ctx["timeout_fallbacks"] = 1
            history = [{"step_name": "verify:code-reviewer", "profile_id": sol["id"], "status": "ok",
                        **{k: sol[k] for k in ("model", "executor", "quota_group")}}]
            with patch.object(store, "list_step_attempts", return_value=history), patch.object(
                store, "commit_step", side_effect=lambda *a, **kw: kw,
            ):
                ctx = state_machine._handle_fix_loop(None, None, {
                    "run_id": "fixture", "retry_count": retry, "context": ctx,
                }, lambda: 1000)["context"]
            self.assertEqual(ctx.get("timeout_fallbacks", 0), 0)
            self.assertEqual(ctx["candidates"], [neon, eco, paid])
            response["candidates"] = [eco, sol]
            self.assertEqual(state_machine._pick_verifier_candidate(ctx, spec), sol)
        response["candidates"] = [eco]
        self.assertEqual(state_machine._pick_verifier_candidate(ctx, spec), eco)

    def test_timeout_and_same_family_recheck_preserve_primary_tiers(self):
        self.use_local_routes()
        by_id = {p["id"]: p for p in json.loads(self.catalog.read_text())["profiles"]}
        eco, neon, paid, sol = (by_id[k] for k in (
            "opencode-deepseek-eco", "agy-neon-xhigh", "opencode-openai-sol", "codex-sol-62-deep"))
        role = "code-reviewer"
        ctx = {"catalog_path": str(self.catalog), "last_exec_profile_id": eco["id"],
               "previous_reviewers": {role: {"default": eco}},
               "verifier_selections": {role: {"candidates": [sol, eco, paid], "same_worker_family": [eco["id"]]}}}
        self.assertEqual(state_machine._timeout_order(ctx, [sol, neon, paid], "codex"), [neon, sol, paid])
        spec = {"role": role, "selection": {}}
        self.assertEqual(state_machine._pick_verifier_candidate(ctx, spec), sol)
        ctx["last_exec_profile_id"] = "codex-sol-62"
        ctx["previous_reviewers"][role]["default"] = sol
        ctx["verifier_selections"][role]["same_worker_family"] = [sol["id"], paid["id"]]
        ctx["verifier_selections"][role]["candidates"] = [eco, sol, neon, paid]
        self.assertEqual(state_machine._pick_verifier_candidate(ctx, spec), neon)
        ctx["previous_reviewers"][role]["finder1"] = sol
        self.assertEqual(state_machine._pick_verifier_candidate(ctx, dict(spec, substep="finder1")), sol)
        ctx["previous_reviewers"][role]["finder1"] = dict(sol, model="old")
        self.assertEqual(state_machine._pick_verifier_candidate(ctx, dict(spec, substep="finder1")), eco)

    def test_standalone_review_rejects_pin_with_delegated_selection(self):
        spec = self.root / "verify.json"
        spec.write_text(json.dumps([{"role": "code-reviewer", "strategy": "standard", "required": True,
                                     "selection": {"required_tools": ["shell"], "allowed_tiers": [3]}}]))
        with redirect_stdout(io.StringIO()) as stdout:
            code = cli.main(["--state-dir", str(self.state), "review", "--repo", str(self.repo),
                             "--base", "main", "--profile", "missing", "--verify-spec", str(spec)])
        self.assertNotEqual(code, 0)
        self.assertIn("cannot_mix_requested_profile_and_verifier_selection", stdout.getvalue())

    def test_policy_selection_conflicts_with_review_pin(self):
        self.set_policy(pr_commands=["true"])
        path = self.state / "repo-profiles/repo.json"
        profile = json.loads(path.read_text())
        profile["verification_policy"]["stages"]["pr"]["verifiers"] = [
            {"role": "code-reviewer", "selection": {"required_tools": ["shell"], "allowed_tiers": [3]}}]
        path.write_text(json.dumps(profile))
        code, result = self.review("--profile", "codex-sol-62", "--preview-policy")
        self.assertNotEqual(code, 0)
        self.assertIn("cannot_mix_requested_profile_and_verifier_selection", str(result))

    def test_verifier_passes_readiness_clock_and_role_exclusions(self):
        ctx = {"catalog_path": str(self.catalog), "readiness_path": str(self.root / "ready.json")}
        spec = {"role": "code-reviewer", "selection": {"allowed_tiers": [2], "required_tools": ["shell"]}}
        ctx["verifier_exclusions"] = {"code-reviewer": ["timed-out"], "other": ["eligible"]}
        with patch.object(state_machine.integrations, "_run_json_tool") as tool:
            state_machine.integrations.verifier_candidates(RunnerConfig(state_dir=self.state), ctx, spec, now=1000)
        args = tool.call_args.args[0]
        self.assertEqual(args[args.index("--disabled-profile") + 1], "timed-out")
        self.assertNotIn("eligible", args)
        self.assertEqual(args[args.index("--readiness") + 1], ctx["readiness_path"])
        self.assertEqual(args[args.index("--now") + 1], "1000")

    def test_review_artifacts_match_through_directory_alias(self):
        alias = self.root / "alias"
        real = self.root / "state-root"
        real.mkdir()
        alias.symlink_to(real, target_is_directory=True)
        generated = state_machine.integrations.generated_review_path
        self.assertTrue(generated(real / "runs/log", alias / "runs", alias / "db"))
        self.assertTrue(generated(real / "db-wal", alias / "runs", alias / "db"))
        self.assertFalse(generated(real / "source.py", alias / "runs", alias / "db"))

    def test_cached_assignment_without_intent_uses_original_planner_goal(self):
        self.use_local_routes()
        ctx = {"catalog_path": str(self.catalog), "selector_input": {"goal": "PDE solver"},
               "assessment": {"spec_status": "sufficient"}}
        spec = {"role": "code-reviewer", "selection": {"allowed_tiers": [2, 3], "required_tools": ["shell"]}}
        rc, out, err = state_machine.integrations.verifier_candidates(RunnerConfig(state_dir=self.state), ctx, spec)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out["routing_intent"], "math")
        self.assertEqual(out["candidates"][0]["model"], "gpt-6.2-sol")

    def test_protected_merge_waits_instead_of_selecting_paid_sol(self):
        self.use_local_routes()
        ctx = {"catalog_path": str(self.catalog), "merge_candidate": {"candidate_sha": "a" * 40},
               "blocked_quota_groups": ["chatgpt-primary", "google-primary"],
               "runtime_cooldowns": {"chatgpt-primary": 1800, "google-primary": 1500}}
        spec = {"role": "code-reviewer", "strategy": "code-review-deep",
                "selection": {"allowed_tiers": [3], "required_tools": ["repository", "shell"]}}
        rc, out, err = state_machine.integrations.verifier_candidates(RunnerConfig(state_dir=self.state), ctx, spec, now=1000)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out["candidates"], [])
        self.assertEqual({item["until"] for item in out["cooldowns"]}, {1500, 1800})

    def test_preexisting_verifier_quota_pauses_only_for_eligible_tiers(self):
        self.use_local_routes()
        self.set_policy(pr_commands=["true"])
        readiness = self.root / "ready.json"
        readiness.write_text(json.dumps({
            "schema_version": 1, "updated_at": 1000, "profiles": {},
            "quota_groups": {key: {"blocked_until": deadline} for key, deadline in [
                ("meta-api", 1020), ("opengateway", 1030), ("google-primary", 1500),
                ("chatgpt-primary", 1800), ("openai-api", 2000)]},
        }))
        readiness.chmod(0o600)
        with patch.object(state_machine, "_resolve_selector_paths", return_value=(
            str(self.catalog), str(readiness), str(self.root / "selector.db"),
        )), patch.object(verifiers, "run_cli") as launch:
            code, result = self.review("--verify-deep-code", now_fn=lambda: 1000)
        launch.assert_not_called()
        self.assertEqual(code, 10, result)
        self.assertEqual(result["resume_after"], 1500)

    def test_preexisting_egm_cooldown_uses_only_trackable_profiles(self):
        self.use_local_routes()
        self.set_policy(pr_commands=["true"])
        plugin = self.root / "egm"
        (plugin / "agents").mkdir(parents=True)
        (plugin / "resources/document_standards").mkdir(parents=True)
        for template in (*verifiers.EGM_LENS_MAP["codebase-details"], "agents/synthesizer.md"):
            (plugin / template).write_text(template)
        spec = self.root / "required.json"
        spec.write_text(json.dumps([{
            "role": "docs-auditor", "strategy": "egm-docs", "target_files": ["code.py"],
            "lenses": ["codebase-details"], "codebase_required_jobs": ["Check API"],
        }]))
        readiness = self.root / "ready.json"
        readiness.write_text(json.dumps({
            "schema_version": 1, "updated_at": 1000, "profiles": {},
            "quota_groups": {key: {"blocked_until": deadline} for key, deadline in [
                ("meta-api", 1400), ("opengateway", 1300), ("google-primary", 1500),
                ("openai-api", 2000)]},
        }))
        readiness.chmod(0o600)
        with patch.object(state_machine, "_resolve_selector_paths", return_value=(
            str(self.catalog), str(readiness), str(self.root / "selector.db"),
        )), patch.dict(os.environ, {"OMB_EGM_PLUGIN_ROOT": str(plugin)}), patch.object(verifiers, "run_cli") as launch:
            code, result = self.review("--verify-spec", str(spec), now_fn=lambda: 1000)
        launch.assert_not_called()
        self.assertEqual(code, 10, result)
        self.assertEqual(result["resume_after"], 1300)

    def test_review_infers_domain_from_explicit_or_planner_goal_only(self):
        self.use_local_routes()
        self.set_policy(pr_commands=["true"])
        sha = self.git("rev-parse", "HEAD")
        plan = self.root / "plan.json"
        plan.write_text(json.dumps({"tasks": [{"task_id": "T", "goal": "저장소 구조 분석"}]}))

        def verify(request, config):
            return CliResult("ok", 0, None, {
                "role": "code-reviewer", "checked_sha": sha, "verdict": "pass",
                "findings": [], "evidence": ["code.py:1"], "unverified_items": [], "next_action": None,
            }, "", "", None, None)

        for args, intent, model in [
            (["--goal", "수렴성을 증명해줘"], "math", "gpt-6.2-sol"),
            (["--plan", str(plan), "--task-id", "T"], "analysis", "gemini-4-neon-high"),
            (["--goal", "수학", "--routing-intent", "analysis"], "analysis", "gemini-4-neon-high"),
            ([], None, "opengateway/deepseek/deepseek-v4.1-flash-eco"),
        ]:
            with self.subTest(args=args), patch.object(state_machine, "run_cli", side_effect=verify) as launch:
                code, result = self.review("--verify-role", "code-reviewer", *args)
                self.assertEqual(code, 0, result)
                self.assertEqual(result["verifier_selections"]["code-reviewer"].get("routing_intent"), intent)
                self.assertEqual(launch.call_args.args[0].model, model)

    def test_deep_review_distinct_finders_and_tier_scoped_quota_retry(self):
        self.use_local_routes()
        self.set_policy(pr_commands=["true"])
        sha = self.git("rev-parse", "HEAD")
        calls = []

        def verify(request, config):
            part = request.step_name.split(":")[-1]
            calls.append((part, request.model))
            if part == "finder2" and request.quota_group == "google-primary":
                return CliResult("quota_429", 1, None, None, "", "", "limited", 300)
            return CliResult("ok", 0, None, {
                "role": "code-reviewer", "checked_sha": sha, "verdict": "pass",
                "findings": ["NIT: code.py:1"] if part == "finder1" else [],
                "evidence": ["code.py:1"], "unverified_items": [], "next_action": None,
            }, "", "", None, None)

        with patch.dict(os.environ, {"OMB_MAX_PARALLEL_VERIFIERS": "1"}), patch.object(
            verifiers, "run_cli", side_effect=verify,
        ):
            code, result = self.review("--verify-deep-code")
        self.assertEqual(code, 0, result)
        self.assertEqual(calls, [
            ("finder1", "gpt-6.2-sol"), ("finder2", "gemini-4-neon-xhigh"),
            ("finder2", "gpt-6.2-sol"), ("synth", "gpt-6.2-sol"),
        ])
        choice = result["verifier_selections"]["code-reviewer"]
        self.assertTrue(all(p["capability_tier"] == 3 and p["quota_group"] != "google-primary"
                            for p in choice["candidates"]))

    def test_egm_full_routes_and_math_override_via_selector_cli(self):
        self.use_local_routes()
        self.set_policy(pr_commands=["true"])
        plugin = self.root / "egm"
        for pair in verifiers.EGM_LENS_MAP.values():
            for rel in filter(None, pair):
                target = plugin / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(rel)
        (plugin / "agents/synthesizer.md").write_text("Synth")
        sha = self.git("rev-parse", "HEAD")
        calls = {}

        def verify(request, config):
            part = request.step_name.split(":")[-1]
            calls[part] = request.model
            if part == "comprehension":
                self.assertNotIn("GoldfishContext", request.prompt)
                self.assertNotIn("Target Standard", request.prompt)
                self.assertNotIn("hidden goal", request.prompt)
            return CliResult("ok", 0, None, {
                "role": "docs-auditor", "checked_sha": sha, "verdict": "pass", "findings": [],
                "evidence": ["code.py:1"], "unverified_items": [], "next_action": None,
            }, "", "", None, None)

        for intent, implementation in [("implementation", "opengateway/deepseek/deepseek-v4.1-flash-eco"),
                                       ("math", "gpt-6.2-sol")]:
            calls.clear()
            with patch.dict(os.environ, {"OMB_EGM_PLUGIN_ROOT": str(plugin)}), patch.object(
                verifiers, "run_cli", side_effect=verify,
            ):
                code, result = self.review("--verify-egm-docs", "code.py", "--egm-preset", "full",
                                           "--routing-intent", intent, "--goal", "hidden goal")
            self.assertEqual(code, 0, result)
            self.assertEqual(calls, {
                "zoom-out": "gemini-4-neon-high", "structural": "gemini-4-neon-high",
                "style": "meta/muse-ember-1.1", "comprehension": "meta/muse-ember-1.1",
                "design": "gpt-6.2-sol", "codebase-details": implementation,
                "implementation-readiness": implementation, "synth": "gpt-6.2-sol",
            })

    def test_timeout_fallback_reuses_preflight_and_can_report_a_defect(self):
        command = "echo matched-pr"
        self.set_policy(pr_commands=[command])
        self.use_local_routes()
        spec = self.root / "review.json"
        spec.write_text(json.dumps([{
            "role": "code-reviewer", "selection": {"required_tools": ["shell"], "allowed_tiers": [2]},
        }]))
        candidate = self.git("rev-parse", "HEAD")
        prompts = []
        models = []
        timeouts = []
        clock = 1700000000

        def review_model(request, config):
            nonlocal clock
            clock += 7
            timeouts.append(request.timeout_sec)
            prompts.append(request.prompt)
            models.append(request.model)
            common = dict(session_id=None, stdout_log_path=None, stderr_log_path=None, retry_after_sec=None)
            if len(prompts) == 1:
                return CliResult(status="timed_out", exit_code=1, error_detail="timeout",
                                 structured_output=None, **common)
            return CliResult(status="ok", exit_code=0, error_detail=None, structured_output={
                "role": "code-reviewer", "verdict": "fail", "findings": ["incorrect value"],
                "checked_sha": candidate, "evidence": ["code.py:1"], "unverified_items": [],
                "next_action": "fix value",
            }, **common)

        with patch.dict(os.environ, {"OMB_PR_REVIEW_BUDGET_SEC": "20"}), patch.object(
            state_machine, "run_cli", side_effect=review_model,
        ), patch.object(
            state_machine.integrations, "run_verification_command",
            wraps=state_machine.integrations.run_verification_command,
        ) as run_command:
            rc, result = self.review("--verify-spec", str(spec), now_fn=lambda: clock)
        self.assertEqual(timeouts, [20, 13])
        run_command.assert_called_once()
        self.assertEqual(len(set(models)), 2)
        self.assertEqual(prompts[0], prompts[1])
        for expected in (self.git("rev-parse", "main"), candidate, command, '"exit_code": 0',
                         "policy-preflight-1-0.log", "중복 실행하지"):
            self.assertIn(expected, prompts[0])
        self.assertNotEqual(rc, 0, result)
        self.assertIn("incorrect value", json.dumps(result))

        prompts.clear()
        timeouts.clear()
        with patch.dict(os.environ, {"OMB_PR_REVIEW_BUDGET_SEC": "7"}), patch.object(
            state_machine, "run_cli", side_effect=review_model,
        ):
            rc, result = self.review("--verify-spec", str(spec), now_fn=lambda: clock)
        self.assertEqual(timeouts, [7])
        self.assertEqual(rc, 1, result)
        self.assertEqual(result["state"], "BLOCKED")

    def test_review_evidence_requires_matching_revisions_and_success(self):
        check = {"command": "suite", "log_path": "suite.log", "exit_code": 0}
        evidence = {"base_sha": "base", "candidate_sha": "head", "invariant_results": [check]}
        self.assertTrue(review_evidence_lines(evidence, "base", "head"))
        self.assertFalse(review_evidence_lines(evidence, "other", "head"))
        self.assertFalse(review_evidence_lines(evidence, "base", "other"))
        self.assertFalse(review_evidence_lines(dict(evidence, failures=["failed"]), "base", "head"))
        self.assertFalse(review_evidence_lines(
            dict(evidence, invariant_results=[dict(check, timed_out=True)]), "base", "head",
        ))
        skipped = dict(check, command="python3 -m unittest", reason="unittest_log_unverified",
                       test_log={"status": "ok", "result": {"test_status": "unverified"}})
        self.assertFalse(review_evidence_lines(
            dict(evidence, invariant_results=[skipped], warnings=[skipped]), "base", "head",
        ))

    def test_egm_unverified_codebase_lens_does_not_restrict_remaining_roles(self):
        spec = {"role": "docs-auditor", "selection": {}, "codebase_required_jobs": ["check"],
                "strategy": "egm-docs", "lenses": ["codebase-details", "style"]}
        ctx = {"verifier_selections": {"docs-auditor": {"cooldowns": [
            {"until": 1500, "executor": "opencode"}, {"until": 1200, "executor": "codex"},
        ]}}}
        self.assertEqual(state_machine._verifier_resets(ctx, [spec], 1000), [1200, 1500])
        ctx["verifier_substeps"] = {"docs-auditor": {"not_run": ["codebase-details"]}}
        self.assertEqual(state_machine._verifier_resets(ctx, [spec], 1000), [1200, 1500])

    def test_review_without_readiness_rejects_wrong_rank_type(self):
        catalog = json.loads(self.catalog.read_text())
        catalog["profiles"][0]["usage_rank"] = "1"
        self.catalog.write_text(json.dumps(catalog))
        self.assertEqual(state_machine._select_review_only_candidates({"catalog_path": str(self.catalog)}, {}),
                         ([], "review_catalog_invalid"))

    def test_standalone_schemas_match_selector(self):
        root = Path(__file__).resolve().parents[2]
        from omb_runner.harness_history import STATES
        schema = json.loads((root / "runner/src/omb_runner/schemas/harness-event-v1.schema.json").read_text())
        self.assertEqual(set(schema["$defs"]["state"]["enum"]), STATES)
        for filename in ("catalog_schema.py", "readiness_schema.py"):
            source = (root / "model-selector/src/model_selector" / filename).read_bytes()
            for package in ("runner/src/omb_runner", "math-runner/src/math_runner"):
                self.assertEqual((root / package / filename).read_bytes(), source, f"{package}/{filename}")
        self.assertEqual((root / "math-runner/src/math_runner/process_groups.py").read_bytes(),
                         (root / "runner/src/omb_runner/process_groups.py").read_bytes())
        # Standalone clients share these helpers. The selector has no copy.
        for filename in ("provider_diagnostics.py", "harness_capture.py",
                         "selector_transport.py", "opencode_stream.py", "route_binding.py", "readiness_recovery.py"):
            self.assertEqual((root / "math-runner/src/math_runner" / filename).read_bytes(),
                             (root / "runner/src/omb_runner" / filename).read_bytes())

    def test_fixed_review_rejects_invalid_catalog_rows(self):
        rows = json.loads(self.catalog.read_text())["profiles"]
        self.assertTrue(state_machine._normalized_review_catalog({"profiles": rows}))
        legacy = dict(rows[0], capability_tier=3)
        normalized = state_machine._normalized_review_catalog({"profiles": [legacy]})
        self.assertEqual(normalized["profiles"][0]["capability_tier"], 3)
        legacy.pop("tools", None)
        for pin in ({"profile": legacy["id"]}, {"lens_profiles": {"style": legacy["id"]}}):
            fixed = state_machine._normalized_review_catalog({"profiles": [legacy]}, fixed_specs=[pin])
            self.assertEqual(fixed["profiles"][0]["tools"], [])
            self.assertFalse(state_machine._normalized_review_catalog(
                {"profiles": [legacy]}, fixed_specs=[dict(pin, selection={})]))
        partial = dict(rows[0], usage_rank=0, latency_rank=0, priority=0)
        for bad in (None, [], [None], [{}], [partial], rows * 2, [dict(rows[0], tools=[{}])]):
            self.assertFalse(state_machine._normalized_review_catalog({"profiles": bad}))

    def test_gui_preference_cannot_promote_paid_fallback(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "catalog.json"
            paid = {"id": "paid", "quota_group": "api", "fallback_only": True}
            normal = {"id": "normal", "quota_group": "local"}
            path.write_text(json.dumps({"profiles": [normal, paid],
                                        "routing_preferences": {"gui_verification": ["paid"]}}))
            ctx = {"catalog_path": str(path), "candidates": [paid, normal]}
            spec = {"strategy": "gui-background"}
            self.assertEqual(state_machine._pick_verifier_candidate(ctx, spec), normal)
            ctx["selector_input"] = {"requested_profile": "normal"}
            self.assertEqual(state_machine._pick_verifier_candidate(ctx, spec), normal)
            ctx["verifier_profile_id"] = "paid"
            self.assertEqual(state_machine._pick_verifier_candidate(ctx, spec), normal)
            self.assertEqual(state_machine._pick_verifier_candidate(ctx, dict(spec, profile="paid")), paid)
            ctx["blocked_quota_groups"] = ["local"]
            self.assertEqual(state_machine._pick_verifier_candidate(ctx, spec), paid)

    def test_unrecoverable_pin_cannot_wait_for_style_fallback(self):
        spec = {"role": "docs", "strategy": "egm-docs", "selection": {},
                "lenses": ["style", "codebase-details"], "codebase_required_jobs": ["check"],
                "lens_profiles": {"codebase-details": "removed"}}
        ctx = {"verifier_selections": {"docs": {
            "candidates": [{"id": "style", "quota_group": "a", "executor": "codex"}],
            "cooldowns": [{"id": "other", "executor": "opencode", "until": 1500}]}}}
        self.assertEqual(state_machine._verifier_resets(ctx, [spec], 1000), [])

    def test_recover_only_after_auth_failure_is_reverified(self):
        from types import SimpleNamespace
        from omb_runner.readiness_recovery import restore_verified_profiles
        from omb_runner.readiness_schema import update_readiness
        ctx = {"disabled_profiles": ["unrelated"]}
        verifiers._record_quota_or_auth(None, "test", ctx, {"id": "peer"},
                                        SimpleNamespace(status="auth_error"), 1100)
        path = self.root / "reverified.json"
        for verified, expected in ((1000, ["unrelated", "peer"]), (1200, ["unrelated"])):
            update_readiness(path, event="set-availability", profile_id="peer",
                             availability="available", verified_by="operator", now=verified)
            restore_verified_profiles(ctx, path, 1300)
            self.assertEqual(ctx["disabled_profiles"], expected)

    def test_same_second_reverification_restores_by_event_order(self):
        from omb_runner.readiness_recovery import note_auth_failure, restore_verified_profiles
        from omb_runner.readiness_schema import update_readiness
        path = self.root / "same-second.json"
        update_readiness(path, event="auth_error", profile_id="peer", now=1000)
        ctx = {"disabled_profiles": ["peer"]}
        note_auth_failure(ctx, path, "peer", 1000)
        # Operator re-verifies in the same wall-clock second, after the failure.
        update_readiness(path, event="set-availability", profile_id="peer",
                         availability="available", verified_by="operator", now=1000)
        restore_verified_profiles(ctx, path, 1000)
        self.assertEqual(ctx["disabled_profiles"], [])
        self.assertEqual(ctx["auth_failed_at"], {})
        # Opposite order: verification before the failure (failure write did
        # not land) must not be restored by the equal timestamp alone.
        ctx2 = {"disabled_profiles": ["peer"]}
        note_auth_failure(ctx2, path, "peer", 1000)  # captures the verify seq
        restore_verified_profiles(ctx2, path, 1000)
        self.assertEqual(ctx2["disabled_profiles"], ["peer"])

    def test_auth_failure_records_lock_committed_sequence_not_reread_verification(self):
        from omb_runner.readiness_recovery import note_auth_failure, restore_verified_profiles
        from omb_runner.readiness_schema import update_readiness
        path = self.root / "auth-order.json"
        failure = update_readiness(path, event="auth_error", profile_id="peer", now=1000)
        ctx = {"disabled_profiles": ["peer"]}
        # Operator re-verifies after the locked failure write but before
        # note_auth_failure consumes the writer's returned sequence.
        update_readiness(path, event="set-availability", profile_id="peer",
                         availability="available", verified_by="operator", now=1000)
        note_auth_failure(ctx, path, "peer", 1000, result=failure)
        self.assertEqual(ctx["auth_failed_seq"]["peer"], failure["availability_seq"])
        restore_verified_profiles(ctx, path, 1000)
        self.assertEqual(ctx["disabled_profiles"], [])

    def test_stale_auth_error_does_not_capture_newer_verification_sequence(self):
        from omb_runner.readiness_recovery import note_auth_failure, restore_verified_profiles
        from omb_runner.readiness_schema import update_readiness
        path = self.root / "stale-auth.json"
        verified = update_readiness(path, event="set-availability", profile_id="peer",
                                    availability="available", verified_by="operator", now=1100)
        stale = update_readiness(path, event="auth_error", profile_id="peer", now=1000)
        self.assertEqual((stale["applied"], stale["stale"]), (False, True))
        self.assertEqual(stale["availability_seq"], verified["availability_seq"])
        ctx = {"disabled_profiles": ["peer"]}
        note_auth_failure(ctx, path, "peer", 1000, result=stale)
        self.assertNotIn("peer", ctx.get("auth_failed_seq", {}))
        restore_verified_profiles(ctx, path, 1200)
        self.assertEqual(ctx["disabled_profiles"], [])
        # Even on write failure (result=None), a strictly newer verification
        # must not be captured as auth_failed_seq.
        ctx_fallback = {"disabled_profiles": ["peer"]}
        note_auth_failure(ctx_fallback, path, "peer", 1000, result=None)
        self.assertNotIn("peer", ctx_fallback.get("auth_failed_seq", {}))
        restore_verified_profiles(ctx_fallback, path, 1200)
        self.assertEqual(ctx_fallback["disabled_profiles"], [])

    def test_failed_auth_write_cannot_reuse_legacy_same_second_verification(self):
        from omb_runner.readiness_recovery import note_auth_failure, restore_verified_profiles
        from omb_runner.readiness_schema import update_readiness
        path = self.root / "legacy.json"
        path.touch(mode=0o600, exist_ok=False)
        path.write_text(json.dumps(dict(schema_version=1, updated_at=1000, quota_groups={}, profiles={
            "peer": dict(availability="available", verified_at=1000, verified_by="operator"),
        })))
        ctx = {"disabled_profiles": ["peer"]}
        note_auth_failure(ctx, path, "peer", 1000, result=None)
        restore_verified_profiles(ctx, path, 1001)
        self.assertEqual(ctx["disabled_profiles"], ["peer"])
        update_readiness(path, event="set-availability", profile_id="peer",
                         availability="available", verified_by="operator", now=1001)
        restore_verified_profiles(ctx, path, 1001)
        self.assertEqual(ctx["disabled_profiles"], [])

    def test_legacy_timers_keep_explicit_blocks(self):
        ctx = {"blocked_quota_groups": ["never", "a", "b"], "quota_resets": [1200, 1500],
               "task_snapshot": {"blocked_quota_groups": ["never"]}}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "readiness.json"
            from omb_runner.readiness_schema import update_readiness
            update_readiness(path, event="quota_429", quota_group="a", blocked_until=1200, now=1000)
            ctx["readiness_path"] = str(path)
            state_machine._expire_runtime_groups(ctx, 1201)
        self.assertEqual(ctx["runtime_cooldowns"], {"b": 1500})
        self.assertEqual(ctx["blocked_quota_groups"], ["b", "never"])

    def test_group_extension_supersedes_worker_and_review_timers(self):
        row = {"id": "peer", "quota_group": "shared", "until": 1100}
        response = {"candidates": [], "cooldowns": [row], "quota_resets": [1100]}
        ctx = {"runtime_cooldowns": {"shared": 1200}, "verifier_selections": {"review": response}}
        self.assertEqual(state_machine._worker_resets(ctx, response, 1000), [1200])
        self.assertEqual(state_machine._verifier_resets(ctx, [{"role": "review", "selection": {}}], 1000), [1200])

    def test_deferred_pin_waits_for_both_profile_and_group(self):
        spec = {"role": "reviewer", "profile": "standard"}
        ctx = {"candidates": [{"id": "standard", "quota_group": "shared", "model": "fresh"}],
               "fixed_review_profiles": {"standard": {"id": "standard", "quota_group": "shared", "model": "fresh"}}, "fixed_review_catalog": str(self.catalog),
               "fixed_review_timers": {"standard": 1600}, "runtime_cooldowns": {"shared": 1500},
               "blocked_quota_groups": ["shared"]}
        self.assertEqual(state_machine._verifier_resets(ctx, [spec], 1000), [1600])
        ctx["blocked_quota_groups"] = []
        self.assertIsNone(state_machine._pick_verifier_candidate(ctx, spec))
        ctx["fixed_review_timers"] = {}
        self.assertEqual(state_machine._pick_verifier_candidate(ctx, spec)["model"], "fresh")
        ctx["fixed_review_profiles"]["standard"]["model"] = "replacement"
        self.assertIsNone(state_machine._pick_verifier_candidate(ctx, spec))

    def test_lens_pin_keeps_delegation_for_unpinned_jobs(self):
        spec = {"role": "docs-auditor", "strategy": "egm-docs", "lens_profiles": {"style": "fixed"},
                "codebase_required_jobs": ["check"]}
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "catalog.json"
            path.write_text(json.dumps({"verifier_routes": {"docs-auditor": {"egm-docs": []}}}))
            spec, = state_machine._with_verifier_defaults([spec], path)
        fixed = {"id": "fixed", "quota_group": "a", "executor": "codex"}
        jobs = {"id": "jobs", "quota_group": "b", "executor": "opencode"}
        ctx = {"candidates": [fixed], "verifier_selections": {"docs-auditor": {"candidates": [fixed, jobs]}}}
        self.assertEqual(state_machine._pick_verifier_candidate(ctx, dict(spec, substep="codebase-details")), jobs)
        self.assertEqual(state_machine._pick_verifier_candidate(ctx, dict(spec, substep="style", profile="fixed")), fixed)

        ctx["verifier_selections"]["docs-auditor"]["candidates"] = [jobs]
        style = dict(spec, substep="style", profile="fixed")
        self.assertIsNone(state_machine._pick_verifier_candidate(ctx, style))
        self.assertEqual(state_machine._step_resets(ctx, style, 1000), set())
        ctx.update(fixed_review_profiles={"fixed": fixed}, fixed_lens_eligible={"docs-auditor": []},
                   fixed_review_catalog=str(path))
        self.assertEqual(state_machine._pick_verifier_candidate(ctx, style), fixed)
        style.pop("default_selection")
        self.assertIsNone(state_machine._pick_verifier_candidate(ctx, style))
        style["selection"] = {"required_tools": ["repository"], "allowed_tiers": [2]}
        ctx["fixed_review_missing_defaults"] = ["fixed"]
        self.assertEqual(state_machine._pick_verifier_candidate(ctx, {"role": "docs", "profile": "fixed"}), fixed)
        self.assertIsNone(state_machine._pick_verifier_candidate(ctx, {"role": "docs"}))
        ctx["fixed_lens_eligible"]["docs-auditor"].append("fixed")
        self.assertEqual(state_machine._pick_verifier_candidate(ctx, style), fixed)
        ctx["fixed_review_ineligible"] = ["fixed"]
        self.assertIsNone(state_machine._pick_verifier_candidate(ctx, style))

    def test_wrong_executor_pin_cannot_wait_on_other_lens(self):
        spec = {"role": "docs", "strategy": "egm-docs", "lenses": ["style", "codebase-details"],
                "codebase_required_jobs": ["review"], "lens_profiles": {"style": "busy", "codebase-details": "wrong"}}
        ctx = {"candidates": [{"id": "busy", "quota_group": "a", "executor": "opencode"},
                              {"id": "wrong", "quota_group": "b", "executor": "codex"}],
               "runtime_cooldowns": {"a": 1500}, "blocked_quota_groups": ["a"]}
        self.assertEqual(state_machine._verifier_resets(ctx, [spec], 1000), [])

    def test_pinned_egm_waits_for_preset_then_synth_only(self):
        spec = {"role": "docs", "strategy": "egm-docs", "preset": "light",
                "profile": "primary", "lens_profiles": {"synth": "final"}}
        ctx = {"candidates": [{"id": "primary", "quota_group": "a"}, {"id": "final", "quota_group": "b"}],
               "runtime_cooldowns": {"a": 1500, "b": 1700}, "blocked_quota_groups": ["a", "b"]}
        self.assertEqual(state_machine._verifier_resets(ctx, [spec], 1000), [1500])
        spec["lenses"] = ["comprehension"]
        ctx["verifier_substeps"] = {"docs": {"lenses": {"comprehension": {}}}}
        self.assertEqual(state_machine._verifier_resets(ctx, [spec], 1000), [1700])
        ctx["blocked_quota_groups"] = ["b"]
        self.assertEqual(state_machine._verifier_resets(ctx, [spec], 1000), [1700])

    def test_optional_cooling_egm_yields_to_required_deep_review(self):
        egm = {"role": "docs", "strategy": "egm-docs", "required": False, "profile": "sol"}
        deep = {"role": "reviewer", "strategy": "code-review-deep", "profile": "neon"}
        ctx = {"candidates": [{"id": "sol", "quota_group": "chatgpt"},
                              {"id": "neon", "quota_group": "google"}],
               "blocked_quota_groups": ["chatgpt"], "runtime_cooldowns": {"chatgpt": 1400}}
        self.assertEqual(state_machine._runnable_verifiers(ctx, [egm, deep], 1000), [deep])
        self.assertEqual(state_machine._runnable_verifiers(ctx, [egm], 1000), [egm])

    def test_pinned_verifier_only_waits_for_its_own_group(self):
        spec = {"role": "reviewer", "profile": "sol"}
        ctx = {"candidates": [{"id": "sol", "quota_group": "chatgpt"}],
               "blocked_quota_groups": ["chatgpt", "meta"], "runtime_cooldowns": {"chatgpt": 1400, "meta": 1200},
               "quota_resets": [1200, 1400]}
        self.assertEqual(state_machine._verifier_resets(ctx, [spec], 1000), [1400])
        ctx["disabled_profiles"] = ["sol"]
        self.assertEqual(state_machine._verifier_resets(ctx, [spec], 1000), [])

    def test_runtime_cooldowns_only_pause_authorized_verifiers(self):
        self.use_local_routes()
        ctx = {"catalog_path": str(self.catalog), "quota_resets": [1200, 1500],
               "blocked_quota_groups": ["chatgpt-primary", "opengateway"],
               "runtime_cooldowns": {"chatgpt-primary": 1200, "opengateway": 1500}}
        spec = {"role": "code-tester", "selection": {"required_tools": ["shell"], "allowed_tiers": [2]}}
        rc, response, err = state_machine.integrations.verifier_candidates(
            RunnerConfig(state_dir=self.state), ctx, spec, now=1000)
        self.assertEqual(rc, 0, err)
        ctx["verifier_selections"] = {"code-tester": response}
        ctx["disabled_profiles"] = [c["id"] for c in response["candidates"]]
        self.assertEqual(state_machine._verifier_resets(ctx, [spec], 1000), [1500])
        ctx["disabled_profiles"].extend(c["id"] for c in response["cooldowns"])
        self.assertEqual(state_machine._verifier_resets(ctx, [spec], 1000), [])

    def test_auth_failure_waits_for_other_eligible_cooling_verifier(self):
        self.set_policy(pr_commands=["true"])
        self.use_local_routes()
        spec = self.root / "tester.json"
        spec.write_text(json.dumps([{
            "role": "code-tester", "selection": {"required_tools": ["shell"], "allowed_tiers": [2]},
        }]))
        readiness = self.root / "ready.json"
        readiness.write_text(json.dumps({"schema_version": 1, "updated_at": 1000, "profiles": {},
                                         "quota_groups": {"opengateway": {"blocked_until": 1500}}}))
        readiness.chmod(0o600)
        failed = CliResult("auth_error", 1, None, None, "", "", "auth", None)
        with patch.object(state_machine, "_resolve_selector_paths", return_value=(
            str(self.catalog), str(readiness), str(self.root / "selector.db"),
        )), patch.object(state_machine, "run_cli", return_value=failed) as launch:
            code, result = self.review("--verify-spec", str(spec), now_fn=lambda: 1000)
        launch.assert_called_once()
        self.assertEqual(code, 10, result)
        self.assertEqual(result["resume_after"], 1500)

    def test_selector_quota_exhaustion_never_launches_premium(self):
        self.set_policy(pr_commands=["true"])
        self.use_local_routes()
        spec = self.root / "tester.json"
        spec.write_text(json.dumps([{
            "role": "code-tester", "selection": {"required_tools": ["shell"], "allowed_tiers": [2]},
        }]))
        limited = CliResult(status="quota_429", exit_code=1, session_id=None, stdout_log_path=None,
                            stderr_log_path=None, error_detail="quota", retry_after_sec=300, structured_output=None)
        with patch.object(state_machine, "run_cli", return_value=limited) as model:
            code, result = self.review("--verify-spec", str(spec))
        self.assertEqual(code, 10, result)
        self.assertEqual(result["state"], "PAUSED_QUOTA")
        self.assertEqual([call.args[0].quota_group for call in model.call_args_list],
                         ["meta-api", "opengateway"])

        catalog = json.loads(self.catalog.read_text())
        for profile in catalog["profiles"]:
            if profile["capability_tier"] == 2:
                profile["availability"] = "unavailable"
        self.catalog.write_text(json.dumps(catalog))
        with patch.object(state_machine, "run_cli", side_effect=AssertionError("unexpected premium call")):
            code, result = self.review("--verify-spec", str(spec))
        self.assertEqual(code, 1, result)
        self.assertEqual(result["state"], "BLOCKED")

    def test_slice_keeps_review_base_invariants_outside_the_worker_diff(self):
        self._run_slice_invariant_case(succeeds=False)

    def test_slice_reuses_the_exact_passing_review_range_once(self):
        self._run_slice_invariant_case(succeeds=True)

    def _run_slice_invariant_case(self, *, succeeds):
        self.set_policy(slice_policy={"test_commands": ["true"]})
        profile_path = self.state / "repo-profiles" / "repo.json"
        profile = json.loads(profile_path.read_text())
        called = self.root / "invariant-bases"
        outcome = "true" if succeeds else "false"
        profile["invariant_rules"] = [{
            "name": "check-earlier-source", "when_paths": ["code.py"],
            "commands": [f'echo "$OMB_DIFF_BASE" >> {shlex.quote(str(called))} && {outcome}'],
            "scope": "gating", "enforcement": "block",
        }]
        profile_path.write_text(json.dumps(profile))
        plan = self.root / "plan.json"
        plan.write_text(json.dumps({
            "plan_id": "slice-context", "project_root": str(self.repo), "goal": "Write docs",
            "tasks": [{"task_id": "T1", "title": "Docs", "goal": "Write docs",
                       "acceptance": ["Docs updated"], "write_paths": ["docs.md"], "read_paths": [],
                       "required_tools": ["repository", "shell"], "verification": []}],
        }))
        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")
        task_base, review_base = self.git("rev-parse", "HEAD"), self.git("rev-parse", "main")
        with closing(store.connect(config.db_path)) as conn:
            with patch.object(state_machine, "drive"):
                state_machine.start_run(conn, config, run_id="slice-context", plan_path=str(plan),
                                        task_id="T1", stage="slice", review_base="main",
                                        authorized=True, now_fn=lambda: 1000)
            ctx = store.load_run(conn, "slice-context")["context"]
            (self.repo / "docs.md").write_text("Document the earlier source change.\n")
            self.git("add", "docs.md")
            self.git("commit", "-qm", "Update docs")
            head = self.git("rev-parse", "HEAD")
            for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"):
                store.commit_step(conn, "slice-context", next_state=state, reason="fixture",
                                  current_sha=head, context=ctx, now=1001)
            with patch.object(state_machine, "run_cli", side_effect=AssertionError("unexpected model")):
                result = state_machine.drive(conn, config, "slice-context", now_fn=lambda: 1002)
            evidence = store.load_run(conn, "slice-context")["context"]["verification_preflight"]

        self.assertEqual(result["state"], "DONE" if succeeds else "BLOCKED")
        self.assertEqual(evidence["base_sha"], task_base)
        self.assertEqual(evidence["invariant_base_sha"], review_base)
        self.assertEqual(any(f.get("gate") == "repo_invariants" for f in evidence["failures"]), not succeeds)
        self.assertEqual(called.read_text().splitlines(), [review_base])

    def test_worker_completion_uses_actual_paths_and_runs_overlapping_commands_once(self):
        command = "echo auth-tests"
        self.set_policy(slice_policy={"rules": [{
            "name": "auth-tests",
            "when_paths": ["src/auth.py"],
            "test_commands": [command],
        }]})
        plan_path = self.root / "plan.json"
        plan_path.write_text(json.dumps({
            "plan_id": "worker-scope",
            "project_root": str(self.repo),
            "goal": "Change a file under src",
            "tasks": [{
                "task_id": "T1",
                "title": "Update implementation",
                "goal": "Add source",
                "acceptance": ["Source tests pass"],
                "write_paths": ["src"],
                "read_paths": [],
                "required_tools": ["repository", "shell"],
                "verification": [command],
            }],
        }), encoding="utf-8")
        candidate = {
            "id": "test-profile", "executor": "codex", "model": "test",
            "effort": "high", "quota_group": "test", "environment": "local",
        }
        config = RunnerConfig(state_dir=self.state, db_path=self.state / "runner.sqlite3")

        def worker(request, config):
            self.assertEqual(request.step_name, "exec")
            source = self.repo / "src" / "auth.py"
            source.parent.mkdir()
            source.write_text("enabled = True\n", encoding="utf-8")
            self.git("add", "src/auth.py")
            self.git("commit", "-qm", "Add auth implementation")
            return CliResult(
                status="ok", exit_code=0, session_id=None, stdout_log_path=None,
                stderr_log_path=None, error_detail=None, retry_after_sec=None,
                structured_output={
                    "status": "completed", "changed_files": ["src/auth.py"],
                    "commit_sha": None, "test_summary": "", "remaining_issues": [],
                    "question": None,
                },
            )

        now = 1700000000
        with closing(store.connect(config.db_path)) as conn:
            # Seed the execution phase without invoking the external planner or selector.
            with patch.object(state_machine, "drive"):
                state_machine.start_run(
                    conn, config, run_id="worker-scope", plan_path=str(plan_path),
                    task_id="T1", stage="slice", authorized=True, now_fn=lambda: now,
                )
            context = store.load_run(conn, "worker-scope")["context"]
            self.assertEqual(context["verification_plan"]["matched_rules"], [])
            context["candidates"] = [candidate]
            for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
                store.commit_step(
                    conn, "worker-scope", next_state=state, reason="test_fixture",
                    context=context, now=now,
                )
            with patch.object(state_machine, "run_cli", side_effect=worker), patch.object(
                state_machine.integrations, "check_candidates", return_value=(
                    0, {"candidates": [candidate]}, "",
                ),
            ), patch.object(
                state_machine.integrations, "run_verification_command",
                wraps=state_machine.integrations.run_verification_command,
            ) as run_command:
                result = state_machine.drive(conn, config, "worker-scope", now_fn=lambda: now)
        self.assertEqual(result["state"], "DONE", result)
        self.assertEqual(result["verification_plan"]["matched_rules"], ["auth-tests"])
        self.assertIn("src/auth.py", result["verification_plan"]["changed_paths"])
        run_command.assert_called_once()
        self.assertEqual(run_command.call_args.args[0], command)


class RunnerTestIsolationContractTests(IsolatedRunnerTestCase):
    def test_host_env_is_ignored_by_shared_test_base(self):
        self.assertEqual(os.environ.get("OMB_IGNORE_HOST_ENV"), "1")
        with tempfile.TemporaryDirectory() as directory:
            host_env = Path(directory) / "host.env"
            host_env.write_text("OMB_MAX_CONCURRENT_RUNS=9\n", encoding="utf-8")
            with patch.dict(os.environ, {"OMB_HOST_ENV_FILE": str(host_env)}, clear=False):
                cfg = RunnerConfig.from_env(state_dir=Path(directory) / "state")
                self.assertEqual(cfg.max_concurrent_runs, 1)

    def test_routing_env_from_outside_test_is_removed_and_restored(self):
        routing = {
            "OMB_RUNNER_DB": "/tmp/outside-test.sqlite3",
            "OMB_RUNNER_STATE_DIR": "/tmp/outside-test-state",
            "OMB_EXEC_TARGET": "local",
        }
        # Simulate values injected into the test process from outside: the
        # shared isolation boundary must hide exactly those keys during the
        # test, leave unrelated variables and host tuning intact, and
        # restore the injected values on exit.
        with patch.dict(os.environ, {**routing, "OMB_UNRELATED_TEST_SENTINEL": "keep"}, clear=False):
            with _isolated_host_tuning():
                for key in routing:
                    self.assertNotIn(key, os.environ)
                self.assertEqual(os.environ["OMB_UNRELATED_TEST_SENTINEL"], "keep")
                self.assertEqual(os.environ.get("OMB_IGNORE_HOST_ENV"), "1")
                # A value set explicitly by the test body inside the
                # isolation context remains effective there.
                os.environ["OMB_EXEC_TARGET"] = "vm"
                self.assertEqual(os.environ["OMB_EXEC_TARGET"], "vm")
                # Nested entry hides the body value; failure inside the
                # nested context restores it exactly, and exiting the outer
                # context restores the originally injected values.
                with self.assertRaises(RuntimeError):
                    with _isolated_host_tuning():
                        self.assertNotIn("OMB_EXEC_TARGET", os.environ)
                        # Nested explicit setting is likewise effective.
                        os.environ["OMB_RUNNER_DB"] = "/tmp/body-set.sqlite3"
                        self.assertEqual(os.environ["OMB_RUNNER_DB"], "/tmp/body-set.sqlite3")
                        raise RuntimeError("nested failure")
                self.assertEqual(os.environ["OMB_EXEC_TARGET"], "vm")
                self.assertNotIn("OMB_RUNNER_DB", os.environ)
            for key, value in routing.items():
                self.assertEqual(os.environ.get(key), value)

    def test_host_memory_pressure_probe_is_isolated_by_shared_test_base(self):
        from omb_runner import cli_runner

        self.assertEqual(os.environ.get("OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB"), "1")
        with patch.object(cli_runner.sys, "platform", "linux"), patch.object(
            cli_runner, "_linux_memory_pressure_level", return_value=4,
        ):
            self.assertEqual(cli_runner._host_memory_pressure_level(3072), 1)

    def test_agent_machinery_root_is_isolated_to_checkout(self):
        expected_root = Path(__file__).resolve().parents[2]
        self.assertEqual(Path(os.environ["AGENT_MACHINERY_ROOT"]).resolve(), expected_root)
