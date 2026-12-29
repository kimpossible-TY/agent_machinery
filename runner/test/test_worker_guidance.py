"""Worker prompt review criteria, retry guidance, and capability escalation on repeated gate failures."""
import json
from pathlib import Path
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase

from omb_runner import state_machine, store, verifiers
from omb_runner.config import RunnerConfig
from omb_runner.review_scope import MalformedCheckpointError

TASK = {
    "goal": "Fix add",
    "write_paths": ["src/app.py", "test/test_app.py"],
    "acceptance": ["add(2, 3) == 5", "test/test_app.py에 회귀 테스트 추가"],
    "verification": ["python3 -m unittest"],
}


def _cand(pid: str, group: str = "chatgpt-primary") -> dict:
    return {"id": pid, "executor": "codex", "model": pid, "effort": "high", "environment": "local", "quota_group": group}


def _catalog(root: Path) -> Path:
    profiles = [
        {"id": "terra", "capability_tier": 2, "usage_rank": 2},
        {"id": "hydro-high", "capability_tier": 2, "usage_rank": 2},
        {"id": "sol", "capability_tier": 3, "usage_rank": 3},
        {"id": "sol-deep", "capability_tier": 3, "usage_rank": 4},
        {"id": "neon", "capability_tier": 3, "usage_rank": 3},
    ]
    path = root / "catalog.json"
    path.write_text(json.dumps({"profiles": profiles}), encoding="utf-8")
    return path


class WorkerPromptTests(IsolatedRunnerTestCase):
    def test_first_attempt_includes_criteria_contexts_and_gate_bar(self):
        prompt = state_machine._build_worker_prompt(
            TASK,
            review_gate={"code_review": True, "code_test": True},
            review_context="### docs/ARCHITECTURE.md\nsingle owner rule",
            review_spec_context="### openspec/specs/x/spec.md\nMUST keep order",
        )
        for item in verifiers.IMPLEMENTER_REVIEW_CRITERIA:
            self.assertIn(item, prompt)
        self.assertIn("BLOCKER 또는 SHOULD_FIX가 1건이라도", prompt)
        self.assertIn("code-tester", prompt)
        self.assertIn("single owner rule", prompt)
        self.assertIn("MUST keep order", prompt)
        self.assertIn("완료 보고 전 자체 점검", prompt)
        self.assertNotIn("재작업 지침", prompt)

    def test_gate_bar_omitted_without_code_verifiers(self):
        prompt = state_machine._build_worker_prompt(TASK, review_gate={"code_review": False, "code_test": False})
        self.assertNotIn("독립 리뷰어", prompt)
        self.assertNotIn("code-tester", prompt)
        self.assertIn("자체 점검 기준", prompt)

    def test_retry_uses_root_cause_guidance_not_narrow_patch(self):
        feedback = {"failures": [{"gate": "verifying", "role": "code-reviewer", "verdict": "fail"}]}
        prompt = state_machine._build_worker_prompt(TASK, fix_feedback=feedback, fresh_session_retry=False)
        self.assertNotIn("이 문제만 수정", prompt)
        for line in state_machine.FIX_RETRY_GUIDANCE:
            self.assertIn(line, prompt)
        self.assertIn('"role": "code-reviewer"', prompt)
        self.assertNotIn("다른 세션", prompt)

    def test_fresh_session_retry_asks_worker_to_inspect_tree(self):
        prompt = state_machine._build_worker_prompt(TASK, fix_feedback={"failures": []}, fresh_session_retry=True)
        self.assertIn("다른 세션", prompt)
        self.assertIn("git log", prompt)

    def test_review_gate_summary_detects_specs_and_roles(self):
        self.assertEqual(
            state_machine._review_gate_summary({"verification_specs": [{"role": "x", "strategy": "code-review-deep"}]}),
            {"code_review": True, "code_test": False},
        )
        self.assertEqual(
            state_machine._review_gate_summary({"verification_roles": ["code-tester"]}),
            {"code_review": False, "code_test": True},
        )
        self.assertEqual(state_machine._review_gate_summary({}), {"code_review": False, "code_test": False})

    def test_prompts_resolve_optional_write_paths_to_validated_list(self):
        spec = {"role": "code-reviewer", "resources": [], "read_only": True}
        omitted = {key: value for key, value in TASK.items() if key != "write_paths"}
        for label, task, expected in (
            ("omitted", omitted, []),
            ("explicit_empty", {**TASK, "write_paths": []}, []),
            ("nonempty", TASK, list(TASK["write_paths"])),
        ):
            with self.subTest(case=label):
                before = json.loads(json.dumps(task))
                worker_prompt = state_machine._build_worker_prompt(task)
                self.assertIn(
                    f"수정 허용 파일(write_paths): {json.dumps(expected, ensure_ascii=False)}",
                    worker_prompt,
                )
                verifier_prompt = state_machine._build_verifier_prompt(
                    task, spec, worker_result=None, current_sha=None,
                )
                self.assertIn(
                    f"수정 허용 범위(write_paths): {json.dumps(expected, ensure_ascii=False)}",
                    verifier_prompt,
                )
                self.assertEqual(task, before)
                if label != "nonempty":
                    self.assertNotIn("write_paths): [\"", worker_prompt)
                    self.assertNotIn("write_paths): [\"", verifier_prompt)

    def test_omitted_verification_builds_worker_prompt_as_empty_list(self):
        omitted = {key: value for key, value in TASK.items() if key != "verification"}
        before = json.loads(json.dumps(omitted))
        prompt = state_machine._build_worker_prompt(omitted)
        self.assertIn("검증 명령(verification): []", prompt)
        self.assertEqual(omitted, before)
        self.assertNotIn("verification", omitted)

    def test_explicit_empty_and_nonempty_verification_render_as_given(self):
        for label, verification, expected in (
            ("explicit_empty", [], []),
            ("nonempty", ["echo ok", "true"], ["echo ok", "true"]),
        ):
            with self.subTest(case=label):
                task = {**TASK, "verification": verification}
                prompt = state_machine._build_worker_prompt(task)
                self.assertIn(
                    f"검증 명령(verification): {json.dumps(expected, ensure_ascii=False)}",
                    prompt,
                )
                self.assertEqual(task["verification"], expected)

    def test_prompts_reject_malformed_present_verification(self):
        malformed = (
            ("null", None),
            ("false", False),
            ("zero", 0),
            ("empty_string", ""),
            ("empty_dict", {}),
            ("non_list_string", "echo ok"),
            ("int", 7),
            ("truthy_dict", {"echo ok": True}),
            ("tuple", ("echo ok",)),
            ("null_item", ["echo ok", None]),
            ("blank_item", ["echo ok", "  "]),
            ("empty_item", [""]),
            ("int_item", [1]),
            ("bool_item", [True]),
            ("dict_item", [{"command": "echo ok"}]),
            ("nested_item", [["echo ok"]]),
            ("nul_item", ["echo\0ok"]),
        )
        for label, bad in malformed:
            with self.subTest(case=label):
                task = {**TASK, "verification": bad}
                with self.assertRaises(MalformedCheckpointError):
                    state_machine._build_worker_prompt(task)

    def test_prompts_reject_malformed_present_write_paths(self):
        spec = {"role": "code-reviewer", "resources": [], "read_only": True}
        malformed = (
            ("truthy_dict", {"src/app.py": True}),
            ("non_list_string", "src/app.py"),
            ("int", 7),
            ("true", True),
            ("null", None),
            ("false", False),
            ("zero", 0),
            ("empty_string", ""),
            ("empty_dict", {}),
            ("tuple", ("src/app.py",)),
            ("null_item", ["src/app.py", None]),
            ("blank_item", ["src/app.py", "  "]),
            ("empty_item", [""]),
            ("int_item", [1]),
            ("bool_item", [True]),
            ("dict_item", [{"src/app.py": True}]),
            ("nested_item", [["src/app.py"]]),
            ("nul_item", ["src/app\0.py"]),
        )
        for label, bad in malformed:
            with self.subTest(case=label):
                task = {**TASK, "write_paths": bad}
                with self.assertRaises(MalformedCheckpointError):
                    state_machine._build_worker_prompt(task)
                with self.assertRaises(MalformedCheckpointError):
                    state_machine._build_verifier_prompt(
                        task, spec, worker_result=None, current_sha=None,
                    )


class EscalationTests(IsolatedRunnerTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.catalog = _catalog(self.root)

    def test_reorders_stronger_candidates_first_weakest_stronger_leading(self):
        ctx = {
            "catalog_path": str(self.catalog),
            "last_exec_profile_id": "terra",
            "candidates": [_cand("terra"), _cand("hydro-high", "google"), _cand("sol-deep"), _cand("neon", "google"), _cand("sol")],
        }
        esc = state_machine._escalate_exec_candidates(ctx)
        self.assertEqual(esc, {"from_profile": "terra", "to_profile": "neon"})
        self.assertEqual([c["id"] for c in ctx["candidates"]], ["neon", "sol", "sol-deep", "terra", "hydro-high"])

    def test_no_escalation_for_single_requested_profile_or_strongest(self):
        for last, cands in (("terra", ["terra"]), ("sol-deep", ["terra", "sol", "sol-deep"])):
            ctx = {"catalog_path": str(self.catalog), "last_exec_profile_id": last, "candidates": [_cand(c) for c in cands]}
            self.assertIsNone(state_machine._escalate_exec_candidates(ctx))
            self.assertEqual([c["id"] for c in ctx["candidates"]], cands)

    def test_no_escalation_without_catalog_strength(self):
        ctx = {"catalog_path": str(self.root / "missing.json"), "last_exec_profile_id": "terra",
               "candidates": [_cand("terra"), _cand("sol")]}
        self.assertIsNone(state_machine._escalate_exec_candidates(ctx))

    def _fix_loop(self, retry_count: int) -> dict:
        conn = store.connect(self.root / f"runner-{retry_count}.sqlite3")
        self.addCleanup(conn.close)
        run = store.create_run(
            conn, run_id=f"esc-{retry_count}", plan_id="p", task_id="t", repo_root=str(self.root),
            base_sha="a" * 40, max_retries=3,
            context={
                "task_snapshot": {**TASK, "task_id": "t"},
                "catalog_path": str(self.catalog),
                "last_exec_profile_id": "terra",
                "candidates": [_cand("terra"), _cand("sol"), _cand("sol-deep")],
                "fix_feedback": {"failures": []},
            }, now=1000,
        )
        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING", "FIX_LOOP"):
            run = store.commit_step(conn, run["run_id"], next_state=state, reason="fixture", context=run["context"],
                                    retry_count=retry_count - 1, now=1000)
        state_machine._handle_fix_loop(conn, RunnerConfig(state_dir=self.root / "state"), run, lambda: 1001)
        return store.load_run(conn, run["run_id"])

    def test_first_retry_keeps_same_profile(self):
        run = self._fix_loop(1)
        self.assertEqual(run["retry_count"], 1)
        self.assertEqual(run["context"]["candidates"][0]["id"], "terra")
        self.assertNotIn("escalations", run["context"])
        self.assertNotIn("verifier_profile_id", run["context"])

    def test_second_retry_escalates_exec_and_pins_reviewer(self):
        escalate = state_machine.ESCALATE_FROM_RETRY
        run = self._fix_loop(escalate)
        ctx = run["context"]
        self.assertEqual(run["retry_count"], escalate)
        self.assertEqual(ctx["candidates"][0]["id"], "sol")
        self.assertEqual(ctx["escalations"], [{"from_profile": "terra", "to_profile": "sol", "retry": escalate}])
        self.assertEqual(ctx["verifier_profile_id"], "terra")
        self.assertEqual(state_machine._pick_next_candidate(ctx)[1]["id"], "sol")
        self.assertEqual(state_machine._pick_verifier_candidate(ctx, {"role": "code-reviewer"})["id"], "terra")

    def test_pinned_reviewer_falls_back_when_quota_blocked(self):
        ctx = {"candidates": [_cand("sol"), _cand("terra", "other")], "verifier_profile_id": "terra",
               "blocked_quota_groups": ["other"]}
        self.assertEqual(state_machine._pick_verifier_candidate(ctx, {"role": "code-reviewer"})["id"], "sol")

    def test_verifier_prefers_routing_preferences_review_over_worker_candidate(self):
        review_cat = self.root / "catalog-review.json"
        review_cat.write_text(
            json.dumps(
                {
                    "routing_preferences": {
                        "implementation": ["opencode-ergo", "codex-sol", "agy-neon-high"],
                        "review": ["codex-sol", "agy-neon-high"],
                    },
                    "profiles": [
                        {
                            "id": "opencode-ergo",
                            "executor": "opencode",
                            "model": "amazon-bedrock/global.amazon.ergo-1.0",
                            "effort": "default",
                            "environment": "local",
                            "quota_group": "aws-bedrock",
                            "capability_tier": 3,
                            "usage_rank": 2,
                            "availability": "available",
                        },
                        {
                            "id": "codex-sol",
                            "executor": "codex",
                            "model": "gpt-6.1-sol",
                            "effort": "high",
                            "environment": "local",
                            "quota_group": "chatgpt-primary",
                            "capability_tier": 3,
                            "usage_rank": 3,
                            "availability": "available",
                        },
                        {
                            "id": "agy-neon-high",
                            "executor": "agy",
                            "model": "gemini-4-neon-high",
                            "effort": "high",
                            "environment": "local",
                            "quota_group": "google-primary",
                            "capability_tier": 3,
                            "usage_rank": 3,
                            "availability": "available",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )
        cands = [
            _cand("opencode-ergo", "aws-bedrock"),
            _cand("codex-sol", "chatgpt-primary"),
            _cand("agy-neon-high", "google-primary"),
        ]
        ctx = {"resolved_catalog_path": str(review_cat), "candidates": cands}
        # Worker is opencode-ergo, verifier separates to codex-sol via routing_preferences.review.
        self.assertEqual(state_machine._pick_next_candidate(ctx)[1]["id"], "opencode-ergo")
        self.assertEqual(state_machine._pick_verifier_candidate(ctx, {"role": "code-reviewer"})["id"], "codex-sol")
        # When chatgpt-primary is blocked, verifier falls back to next review preference (agy-neon-high).
        ctx_blocked = {**ctx, "blocked_quota_groups": ["chatgpt-primary"]}
        self.assertEqual(state_machine._pick_verifier_candidate(ctx_blocked, {"role": "code-reviewer"})["id"], "agy-neon-high")
        # Explicit spec["profile"] still overrides routing_preferences.review.
        self.assertEqual(
            state_machine._pick_verifier_candidate(ctx, {"role": "code-reviewer", "profile": "opencode-ergo"})["id"],
            "opencode-ergo",
        )
        # On retry 2 escalation (ergo (3,2) -> sol (3,3)), verifier stays pinned to codex-sol (not downgraded to ergo).
        conn = store.connect(self.root / "runner-ergo-esc.sqlite3")
        self.addCleanup(conn.close)
        run = store.create_run(
            conn,
            run_id="ergo-esc",
            plan_id="p",
            task_id="t",
            repo_root=str(self.root),
            base_sha="a" * 40,
            max_retries=3,
            context={
                "task_snapshot": {**TASK, "task_id": "t"},
                "resolved_catalog_path": str(review_cat),
                "last_exec_profile_id": "opencode-ergo",
                "candidates": cands,
                "fix_feedback": {"failures": []},
            },
            now=1000,
        )
        escalate = state_machine.ESCALATE_FROM_RETRY
        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING", "FIX_LOOP"):
            run = store.commit_step(
                conn,
                run["run_id"],
                next_state=state,
                reason="fixture",
                context=run["context"],
                retry_count=escalate - 1,
                now=1000,
            )
        state_machine._handle_fix_loop(conn, RunnerConfig(state_dir=self.root / "state"), run, lambda: 1001)
        updated = store.load_run(conn, run["run_id"])
        self.assertEqual(updated["context"]["candidates"][0]["id"], "codex-sol")
        self.assertEqual(updated["context"]["verifier_profile_id"], "codex-sol")
        self.assertEqual(state_machine._pick_verifier_candidate(updated["context"], {"role": "code-reviewer"})["id"], "codex-sol")


class TieredFixLoopRoutingTests(IsolatedRunnerTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._seq = 0
        self.catalog_path = self.root / "catalog-tiered.json"
        self.catalog_path.write_text(
            json.dumps(
                {
                    "version": "tiered-fix-test-v1",
                    "routing_preferences": {
                        "implementation": ["opencode-deepseek-ultrafast", "agy-hydrogen-high", "codex-sol", "agy-neon-high"],
                        "review": ["codex-sol", "agy-neon-high"],
                    },
                    "profiles": [
                        {
                            "id": "opencode-deepseek-ultrafast",
                            "executor": "opencode",
                            "model": "opengateway/deepseek/deepseek-v4.1-flash-ultrafast",
                            "effort": "default",
                            "environment": "local",
                            "quota_group": "opengateway",
                            "capability_tier": 2,
                            "usage_rank": 2,
                            "latency_rank": 1,
                            "priority": 5,
                            "tools": ["repository", "shell"],
                            "availability": "available",
                        },
                        {
                            "id": "agy-hydrogen-high",
                            "executor": "agy",
                            "model": "gemini-4-hydrogen-high",
                            "effort": "high",
                            "environment": "local",
                            "quota_group": "google-primary",
                            "capability_tier": 2,
                            "usage_rank": 2,
                            "latency_rank": 2,
                            "priority": 13,
                            "tools": ["repository", "shell"],
                            "availability": "available",
                        },
                        {
                            "id": "codex-sol",
                            "executor": "codex",
                            "model": "gpt-6.1-sol",
                            "effort": "high",
                            "environment": "local",
                            "quota_group": "chatgpt-primary",
                            "capability_tier": 3,
                            "usage_rank": 3,
                            "latency_rank": 3,
                            "priority": 1,
                            "tools": ["repository", "shell"],
                            "availability": "available",
                        },
                        {
                            "id": "agy-neon-high",
                            "executor": "agy",
                            "model": "gemini-4-neon-high",
                            "effort": "high",
                            "environment": "local",
                            "quota_group": "google-primary",
                            "capability_tier": 3,
                            "usage_rank": 3,
                            "latency_rank": 3,
                            "priority": 15,
                            "tools": ["repository", "shell"],
                            "availability": "available",
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _run_fix_loop(
        self,
        *,
        last_exec: str,
        candidates: list[dict],
        failures: list[dict],
        retry_before: int = 0,
        selector_input: dict | None = None,
        assessment: dict | None = None,
    ) -> dict:
        self._seq += 1
        conn = store.connect(self.root / f"runner-{self._seq}.sqlite3")
        self.addCleanup(conn.close)
        run = store.create_run(
            conn,
            run_id=f"run-{self._seq}",
            plan_id="p",
            task_id="t",
            repo_root=str(self.root),
            base_sha="a" * 40,
            max_retries=3,
            context={
                "task_snapshot": {**TASK, "task_id": "t"},
                "catalog_path": str(self.catalog_path),
                "resolved_catalog_path": str(self.catalog_path),
                "last_exec_profile_id": last_exec,
                "candidates": candidates,
                "selector_input": selector_input or {"required_tools": ["repository", "shell"]},
                "assessment": assessment or {"minimum_tier": 3, "requires_gui": False},
                "fix_feedback": {"failures": failures},
            },
            now=1000,
        )
        for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING", "FIX_LOOP"):
            run = store.commit_step(
                conn,
                run["run_id"],
                next_state=st,
                reason="fixture",
                context=run["context"],
                retry_count=retry_before,
                now=1000,
            )
        state_machine._handle_fix_loop(conn, RunnerConfig(state_dir=self.root / "state"), run, lambda: 1001)
        return store.load_run(conn, run["run_id"])

    def test_classify_fix_loop_failures_three_ways(self):
        classify = state_machine._classify_fix_loop_failures
        self.assertEqual(classify([]), "standard")
        self.assertEqual(classify([{"gate": "clean_commit", "reason": "working_tree_dirty"}]), "light")
        self.assertEqual(
            classify([{"gate": "verification", "command": "yarn lint:readers", "timed_out": False}]),
            "light",
        )
        self.assertEqual(
            classify([
                {
                    "gate": "verifying",
                    "role": "code-reviewer",
                    "verdict": "fail",
                    "findings": ["SHOULD_FIX: a.py:1 clean up unused helper", "NIT: a.py:5 typo"],
                }
            ]),
            "light",
        )
        # >=3 SHOULD_FIX stays standard (not light)
        self.assertEqual(
            classify([
                {
                    "gate": "verifying",
                    "role": "code-reviewer",
                    "verdict": "fail",
                    "findings": ["SHOULD_FIX: 1", "SHOULD_FIX: 2", "SHOULD_FIX: 3"],
                }
            ]),
            "standard",
        )
        # Unit test or code-tester failure stays standard
        self.assertEqual(
            classify([{"gate": "verification", "command": "python3 -m unittest tests/test_app.py", "timed_out": False}]),
            "standard",
        )
        self.assertEqual(
            classify([{"gate": "verifying", "role": "code-tester", "verdict": "fail", "findings": ["SHOULD_FIX: 1"]}]),
            "standard",
        )
        # Unstructured reviewer finding fails safe to standard
        self.assertEqual(
            classify([{"gate": "verifying", "role": "code-reviewer", "verdict": "fail", "findings": ["race condition"]}]),
            "standard",
        )
        # Any BLOCKER triggers severe even when combined with mechanical failures
        self.assertEqual(
            classify([
                {"gate": "clean_commit", "reason": "working_tree_dirty"},
                {"gate": "verifying", "role": "code-reviewer", "verdict": "fail", "findings": ["BLOCKER: auth bypass"]},
            ]),
            "severe",
        )

    def test_tier3_light_failure_downgrades_to_tier2_and_pins_tier3_verifier_then_recovers_on_retry2(self):
        cat_profiles = {p["id"]: p for p in json.loads(self.catalog_path.read_text(encoding="utf-8"))["profiles"]}
        cands = [
            {k: cat_profiles[pid][k] for k in ("id", "executor", "model", "effort", "environment", "quota_group")}
            for pid in ("agy-neon-high", "codex-sol")
        ]
        light_failures = [
            {"gate": "clean_commit", "reason": "working_tree_dirty"},
            {
                "gate": "verifying",
                "role": "code-reviewer",
                "verdict": "fail",
                "findings": ["SHOULD_FIX: home.py:12 extract constant"],
            },
        ]
        r1 = self._run_fix_loop(last_exec="agy-neon-high", candidates=cands, failures=light_failures, retry_before=0)
        ctx1 = r1["context"]
        self.assertEqual(r1["retry_count"], 1)
        self.assertEqual(ctx1["candidates"][0]["id"], "opencode-deepseek-ultrafast")
        self.assertEqual([c["id"] for c in ctx1["candidates"][1:]], ["agy-neon-high", "codex-sol"])
        self.assertEqual(ctx1["fix_minimum_tier_override"], 2)
        self.assertEqual(ctx1["verifier_profile_id"], "codex-sol")
        self.assertEqual(ctx1["fix_routing"][-1]["action"], "downgrade")

        # Verify model_selector check-candidates honors the capped dispatch tier while keeping all other checks.
        cfg = RunnerConfig(state_dir=self.root / "state")
        pkt = self.root / "dispatch-pkt.json"
        pkt.write_text(
            json.dumps({
                "task": {"task_id": "t", "goal": "g", "environment": "local", "required_tools": ["repository", "shell"]},
                "candidates": ctx1["candidates"],
                "assessment": {"minimum_tier": 2, "requires_gui": False},
            }),
            encoding="utf-8",
        )
        rc, checked, _ = state_machine.integrations.check_candidates(cfg, pkt, str(self.catalog_path), None, 1001)
        self.assertEqual(rc, 0)
        self.assertEqual([c["id"] for c in checked["candidates"]], ["opencode-deepseek-ultrafast", "agy-neon-high", "codex-sol"])

        # If the downgraded Tier-2 retry still fails, retry 2 clears the override and escalates back to Tier-3.
        r2 = self._run_fix_loop(
            last_exec="opencode-deepseek-ultrafast",
            candidates=ctx1["candidates"],
            failures=light_failures,
            retry_before=1,
        )
        ctx2 = r2["context"]
        self.assertEqual(r2["retry_count"], 2)
        self.assertIsNone(ctx2["fix_minimum_tier_override"])
        self.assertIn(ctx2["candidates"][0]["id"], ("agy-neon-high", "codex-sol"))
        self.assertEqual(ctx2["escalations"][-1]["from_profile"], "opencode-deepseek-ultrafast")

    def test_tier2_light_failure_keeps_session_and_blocker_escalates_on_retry1(self):
        cands = [
            _cand("opencode-deepseek-ultrafast", "opengateway"),
            _cand("agy-neon-high", "google-primary"),
            _cand("codex-sol", "chatgpt-primary"),
        ]
        # Already Tier 2 + light failure -> keep same model & prompt cache (no switch)
        r_keep = self._run_fix_loop(
            last_exec="opencode-deepseek-ultrafast",
            candidates=cands,
            failures=[{"gate": "verifying", "role": "code-reviewer", "verdict": "fail", "findings": ["SHOULD_FIX: minor"]}],
            retry_before=0,
            assessment={"minimum_tier": 2, "requires_gui": False},
        )
        self.assertEqual(r_keep["context"]["candidates"][0]["id"], "opencode-deepseek-ultrafast")
        self.assertEqual(r_keep["context"]["fix_routing"][-1]["action"], "keep_session")
        self.assertIsNone(r_keep["context"]["fix_minimum_tier_override"])

        # Tier 2 + BLOCKER -> early escalation on retry 1!
        r_esc = self._run_fix_loop(
            last_exec="opencode-deepseek-ultrafast",
            candidates=cands,
            failures=[{"gate": "verifying", "role": "code-reviewer", "verdict": "fail", "findings": ["BLOCKER: lock inversion"]}],
            retry_before=0,
            assessment={"minimum_tier": 2, "requires_gui": False},
        )
        self.assertEqual(r_esc["retry_count"], 1)
        self.assertIn(r_esc["context"]["candidates"][0]["id"], ("agy-neon-high", "codex-sol"))
        self.assertEqual(r_esc["context"]["escalations"][-1]["retry"], 1)
        self.assertEqual(r_esc["context"]["fix_routing"][-1]["action"], "escalate")
        self.assertEqual(r_esc["context"]["fix_routing"][-1]["severity"], "severe")

    def test_explicit_requested_profile_never_downgrades(self):
        cands = [_cand("agy-neon-high", "google-primary")]
        r = self._run_fix_loop(
            last_exec="agy-neon-high",
            candidates=cands,
            failures=[{"gate": "clean_commit", "reason": "working_tree_dirty"}],
            retry_before=0,
            selector_input={"required_tools": ["repository", "shell"], "requested_profile": "agy-neon-high"},
        )
        self.assertEqual([c["id"] for c in r["context"]["candidates"]], ["agy-neon-high"])
        self.assertEqual(r["context"]["fix_routing"][-1]["action"], "keep_session")
        self.assertIsNone(r["context"]["fix_minimum_tier_override"])


if __name__ == "__main__":
    unittest.main()
