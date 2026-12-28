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
from runner_test_case import IsolatedRunnerTestCase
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
        self.assertIs(verifier_task(ctx), task)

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
                        {"role": "gui-design-reviewer", "strategy": "gui-design", "profile": "test-profile"},
                    ]},
                },
            },
        }), encoding="utf-8")
        self.git("add", ".omb-runner.json")
        self.git("commit", "-qm", "Configure required GUI design review")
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

    def test_timeout_fallback_reuses_preflight_and_can_report_a_defect(self):
        command = "echo matched-pr"
        self.set_policy(pr_commands=[command])
        catalog_path = Path(__file__).resolve().parents[2] / "model-selector/config/catalog.local.json"
        catalog = json.loads(catalog_path.read_text())
        for profile in catalog["profiles"]:
            profile["availability"] = "available"
        self.catalog.write_text(json.dumps(catalog))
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

    def test_selector_quota_exhaustion_never_launches_premium(self):
        self.set_policy(pr_commands=["true"])
        catalog_path = Path(__file__).resolve().parents[2] / "model-selector/config/catalog.local.json"
        catalog = json.loads(catalog_path.read_text())
        for profile in catalog["profiles"]:
            profile["availability"] = "available"
        self.catalog.write_text(json.dumps(catalog))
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
        model.assert_called_once()
        self.assertEqual(model.call_args.args[0].quota_group, "opengateway")

        for profile in catalog["profiles"]:
            if profile["capability_tier"] == 2:
                profile["availability"] = "unavailable"
        self.catalog.write_text(json.dumps(catalog))
        with patch.object(state_machine, "run_cli", side_effect=AssertionError("unexpected premium call")):
            code, result = self.review("--verify-spec", str(spec))
        self.assertEqual(code, 1, result)
        self.assertEqual(result["state"], "BLOCKED")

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

    def test_host_memory_pressure_probe_is_isolated_by_shared_test_base(self):
        from omb_runner import cli_runner

        self.assertEqual(os.environ.get("OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB"), "1")
        with patch.object(cli_runner.sys, "platform", "linux"), patch.object(
            cli_runner, "_linux_memory_pressure_level", return_value=4,
        ):
            self.assertEqual(cli_runner._host_memory_pressure_level(3072), 1)
