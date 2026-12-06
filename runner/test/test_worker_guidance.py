"""Worker prompt review criteria, retry guidance, and capability escalation on repeated gate failures."""
import json
from pathlib import Path
import tempfile
import unittest

from omb_runner import state_machine, store, verifiers
from omb_runner.config import RunnerConfig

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


class WorkerPromptTests(unittest.TestCase):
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


class EscalationTests(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
