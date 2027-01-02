"""Regression tests: protected-merge argv, verifier substeps, dispatch order."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from runner_test_case import IsolatedRunnerTestCase

from omb_runner import integrations, state_machine, store
from omb_runner.adapters.base import CliResult
from omb_runner.config import RunnerConfig


def _cand(pid, model="m", group="g"):
    return {"id": pid, "executor": "opencode", "model": model, "effort": "high",
            "environment": "local", "quota_group": group}


class IntegrationsArgvTests(unittest.TestCase):
    def _argv(self, *, merge=True, catalog_profiles=None, worker_model="worker-model",
              task=None, extra_ctx=None):
        captured = {}

        def fake(argv, **kw):
            captured["argv"] = argv
            return 0, {"candidates": []}, ""

        cfg = RunnerConfig(state_dir=Path(tempfile.mkdtemp()))
        catalog = Path(tempfile.mkdtemp()) / "catalog.json"
        catalog.write_text(json.dumps({"profiles": catalog_profiles or [
            {"id": "worker-1", "model": "worker-model", "family": "fam-a"}]}))
        ctx = {
            "catalog_path": str(catalog),
            "candidates": [_cand("worker-1", model=worker_model)],
            "last_exec_profile_id": "worker-1",
            "task_snapshot": task or {"routing_intent": "math"},
        }
        if merge:
            ctx["merge_candidate"] = {"candidate_sha": "x"}
        if extra_ctx:
            ctx.update(extra_ctx)
        spec = {"role": "code-reviewer", "strategy": "code-review-deep",
                "selection": {"required_tools": ["shell"], "allowed_tiers": [3]},
                "codebase_required_jobs": ["check-docs"]}
        with patch.object(integrations, "_run_json_tool", side_effect=fake):
            integrations.verifier_candidates(cfg, ctx, spec)
        return captured["argv"]

    def _has(self, argv, expected):
        return any(argv[i:i+len(expected)] == expected for i in range(len(argv)))

    def test_verifier_candidates_forwards_protected_strategy_worker_and_codebase(self):
        argv = self._argv(merge=True)
        for expected in (["--protected-merge"], ["--strategy", "code-review-deep"],
                         ["--worker-profile", "worker-1"], ["--worker-model", "worker-model"],
                         ["--worker-family", "fam-a"], ["--codebase-required-jobs"]):
            self.assertTrue(self._has(argv, expected), f"missing {expected} in {argv}")
        # Protected merge reviews omit both domain hints.
        self.assertFalse(self._has(argv, ["--routing-intent", "math"]))
        self.assertFalse(self._has(argv, ["--goal-stdin"]))

    def test_verifier_candidates_nonprotected_forwards_routing_intent(self):
        argv = self._argv(merge=False)
        self.assertFalse(self._has(argv, ["--protected-merge"]))
        self.assertTrue(self._has(argv, ["--routing-intent", "math"]))

    def test_saved_task_intent_precedes_goal_on_the_real_selector_cli(self):
        selector = Path(__file__).resolve().parents[2] / "model-selector"
        ctx = {"catalog_path": str(selector / "examples/catalog.json"),
               "task_snapshot": {"routing_intent": "analysis"},
               "selector_input": {"goal": "Prove convergence"}}
        spec = {"role": "code-reviewer", "strategy": "code-review-deep",
                "selection": {"required_tools": ["shell"], "allowed_tiers": [3]}}
        with tempfile.TemporaryDirectory() as tmp:
            cfg = RunnerConfig(state_dir=Path(tmp), model_selector_root=selector)
            rc, result, err = integrations.verifier_candidates(cfg, ctx, spec, now=1200)
        self.assertEqual(rc, 0, err)
        self.assertIn("candidates", result)

    def test_protected_plan_omits_goal_without_a_merge_candidate(self):
        argv = self._argv(merge=False, extra_ctx={
            "verification_plan": {"stage": "merge"},
            "selector_input": {"goal": "recheck"},
            "runtime_cooldowns": {"pool": 2000}, "blocked_quota_groups": ["pool"],
            "last_exec_model": "executed", "last_exec_family": "actual",
        })
        self.assertNotIn("--goal-stdin", argv)
        self.assertFalse(any(arg.startswith("--routing-intent") for arg in argv))
        for option in ("--strategy", "--codebase-required-jobs", "--worker-model", "--cooling-group"):
            self.assertEqual(sum(a.split("=")[0] == option for a in argv), 1, option)
        self.assertTrue(self._has(argv, ["--worker-model", "executed"]))
        self.assertTrue(self._has(argv, ["--worker-family", "actual"]))

    def test_reused_worker_id_omits_mismatched_catalog_family(self):
        argv = self._argv(
            merge=False, worker_model="old-model",
            catalog_profiles=[{"id": "worker-1", "model": "new-model", "family": "fam-b"}])
        self.assertTrue(self._has(argv, ["--worker-model", "old-model"]))
        self.assertFalse(self._has(argv, ["--worker-family", "fam-b"]))


class VerifierSubstepPickTests(unittest.TestCase):
    def setUp(self):
        self.ctx = {
            "candidates": [], "blocked_quota_groups": [], "disabled_profiles": [],
            "verifier_selections": {"code-reviewer": {
                "candidates": [_cand("plain-first"), _cand("finder2-special"), _cand("synth-special")],
                "substeps": {"finder1": ["plain-first"], "finder2": ["finder2-special"],
                             "synth": ["synth-special", "plain-first"]},
            }},
        }
        self.spec = {"role": "code-reviewer", "strategy": "code-review-deep",
                     "selection": {"required_tools": [], "allowed_tiers": [3]}}

    def test_finder2_uses_its_substep_order(self):
        picked = state_machine._pick_verifier_candidate(
            self.ctx, {**self.spec, "substep": "finder2"})
        self.assertEqual(picked["id"], "finder2-special")

    def test_synth_uses_synth_substep_order(self):
        picked = state_machine._pick_verifier_candidate(
            self.ctx, {**self.spec, "substep": "synth"})
        self.assertEqual(picked["id"], "synth-special")


class DispatchOrderTests(IsolatedRunnerTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_recheck_order_and_assigned_fallbacks_win_over_stale_primary(self):
        conn = store.connect(self.root / "runner.sqlite3")
        self.addCleanup(conn.close)
        paid = _cand("paid-primary", model="paid-model", group="paid-g")
        regular = _cand("regular", model="regular-model", group="reg-g")
        run = store.create_run(
            conn, run_id="run-order", plan_id="p", task_id="t",
            repo_root=str(self.root), base_sha="a" * 40, max_retries=2,
            context={
                "task_snapshot": {"goal": "g", "write_paths": ["a.py"], "acceptance": ["ok"], "verification": []},
                "selector_input": {"goal": "g", "acceptance": ["ok"], "required_tools": ["repository", "shell"]},
                "catalog_path": str(self.root / "catalog.json"),
                "candidates": [paid, regular],
                "candidate_order": ["paid-primary", "regular"],
                "active_candidate_idx": 0,
            }, now=1000)
        for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
            run = store.commit_step(conn, run["run_id"], next_state=st, reason="fixture",
                                    context=run["context"], now=1000)
        cfg = RunnerConfig(state_dir=self.root / "state")
        seen = {}

        def fake_run(req, config):
            seen["model"] = req.model
            return CliResult(status="ok", exit_code=0, session_id="s1",
                             structured_output={"status": "completed", "changed_files": [],
                                                "commit_sha": None, "test_summary": "ok",
                                                "remaining_issues": [], "question": None},
                             stdout_log_path="", stderr_log_path="", error_detail=None,
                             retry_after_sec=None)

        with patch.object(state_machine, "run_cli", side_effect=fake_run), \
             patch.object(state_machine.integrations, "check_candidates",
                          return_value=(0, {"candidates": [regular, paid], "quota_resets": []}, "")):
            state_machine._handle_executing(conn, cfg, run, lambda: 1001)
        self.assertEqual(seen["model"], "regular-model")
        packet = json.loads((self.root / "state" / "runs" / "run-order"
                             / "dispatch-candidates.json").read_text())
        self.assertIn("regular", packet["assigned_fallback_ids"])
        self.assertIn("paid-primary", packet["assigned_fallback_ids"])

    def test_deferred_recovery_preserves_saved_candidate_order(self):
        conn = store.connect(self.root / "runner.sqlite3")
        self.addCleanup(conn.close)
        first = _cand("first", model="model-a", group="g-a")
        second = _cand("second", model="model-b", group="g-b")
        run = store.create_run(
            conn, run_id="run-deferred-order", plan_id="p", task_id="t",
            repo_root=str(self.root), base_sha="a" * 40, max_retries=2,
            context={
                "task_snapshot": {"goal": "g", "write_paths": ["a.py"], "acceptance": ["ok"], "verification": []},
                "selector_input": {"goal": "g", "acceptance": ["ok"], "required_tools": ["repository", "shell"]},
                "catalog_path": str(self.root / "catalog.json"),
                "candidates": [second],
                "deferred_fallbacks": [first],
                "candidate_order": ["first", "second"],
                "quota_resets": [1200],
                "active_candidate_idx": 0,
            }, now=1000)
        for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
            run = store.commit_step(conn, run["run_id"], next_state=st, reason="fixture",
                                    context=run["context"], now=1000)
        cfg = RunnerConfig(state_dir=self.root / "state")
        seen = {}

        def echo_candidates(_config, packet_path, *_args):
            packet = json.loads(Path(packet_path).read_text())
            seen["packet_ids"] = [c["id"] for c in packet["candidates"]]
            return 0, {"candidates": packet["candidates"], "quota_resets": []}, ""

        def fake_run(req, config):
            seen["model"] = req.model
            return CliResult(status="ok", exit_code=0, session_id="s1",
                             structured_output={"status": "completed", "changed_files": [],
                                                "commit_sha": None, "test_summary": "ok",
                                                "remaining_issues": [], "question": None},
                             stdout_log_path="", stderr_log_path="", error_detail=None,
                             retry_after_sec=None)

        with patch.object(state_machine, "run_cli", side_effect=fake_run), \
             patch.object(state_machine.integrations, "check_candidates", side_effect=echo_candidates):
            after = state_machine._handle_executing(conn, cfg, run, lambda: 1300)
        self.assertEqual(seen["packet_ids"], ["first", "second"])
        self.assertEqual(seen["model"], "model-a")
        self.assertEqual(after["context"]["candidate_order"], ["first", "second"])

    def test_real_check_candidates_preserves_saved_deferred_order(self):
        """Exercise the actual Runner->model-selector check-candidates path."""
        conn = store.connect(self.root / "runner.sqlite3")
        self.addCleanup(conn.close)
        def profile(pid, model, group):
            return {**_cand(pid, model=model, group=group), "tools": ["repository", "shell"],
                    "capability_tier": 3, "usage_rank": 3, "latency_rank": 3, "priority": 1,
                    "availability": "available"}
        first = profile("first", "model-a", "g-a")
        second = profile("second", "model-b", "g-b")
        catalog = self.root / "catalog.json"
        catalog.write_text(json.dumps({"version": "v1", "profiles": [first, second]}))
        task = {"task_id": "task-1", "goal": "prove a theorem", "acceptance": ["ok"],
                "required_tools": ["repository", "shell"], "preference": "balanced",
                "environment": "local"}
        route_first = {k: first[k] for k in ("id", "executor", "model", "effort", "environment", "quota_group")}
        route_second = {k: second[k] for k in ("id", "executor", "model", "effort", "environment", "quota_group")}
        run = store.create_run(
            conn, run_id="run-real-order", plan_id="p", task_id="t",
            repo_root=str(self.root), base_sha="a" * 40, max_retries=2,
            context={
                "task_snapshot": {"goal": "g", "write_paths": ["a.py"], "acceptance": ["ok"], "verification": []},
                "selector_input": task,
                "assessment": {"minimum_tier": 3, "independent_verification_recommended": True,
                               "routing_intent": "math", "spec_status": "sufficient"},
                "catalog_path": str(catalog),
                "candidates": [route_second],
                "deferred_fallbacks": [route_first],
                "candidate_order": ["first", "second"],
                "quota_resets": [1200],
                "active_candidate_idx": 0,
            }, now=1000)
        for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
            run = store.commit_step(conn, run["run_id"], next_state=st, reason="fixture",
                                    context=run["context"], now=1000)
        cfg = RunnerConfig(state_dir=self.root / "state")
        seen = {}

        def fake_run(req, config):
            seen["model"] = req.model
            return CliResult(status="ok", exit_code=0, session_id="s1",
                             structured_output={"status": "completed", "changed_files": [],
                                                "commit_sha": None, "test_summary": "ok",
                                                "remaining_issues": [], "question": None},
                             stdout_log_path="", stderr_log_path="", error_detail=None,
                             retry_after_sec=None)

        with patch.object(state_machine, "run_cli", side_effect=fake_run):
            state_machine._handle_executing(conn, cfg, run, lambda: 1300)
        self.assertEqual(seen["model"], "model-a")

    def test_runtime_cooldown_reaches_recheck_and_survives_empty_response(self):
        conn = store.connect(self.root / "runner.sqlite3")
        self.addCleanup(conn.close)
        cand = _cand("worker", model="m", group="g-runtime")
        run = store.create_run(
            conn, run_id="run-runtime-cool", plan_id="p", task_id="t",
            repo_root=str(self.root), base_sha="a" * 40, max_retries=2,
            context={
                "task_snapshot": {"goal": "g", "write_paths": ["a.py"], "acceptance": ["ok"], "verification": []},
                "selector_input": {"goal": "g", "acceptance": ["ok"], "required_tools": ["repository", "shell"]},
                "catalog_path": str(self.root / "catalog.json"),
                "candidates": [cand],
                "candidate_order": ["worker"],
                "quota_resets": [1500],
                "runtime_cooldowns": {"g-runtime": 1500},
                "active_candidate_idx": 0,
            }, now=1000)
        for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
            run = store.commit_step(conn, run["run_id"], next_state=st, reason="fixture",
                                    context=run["context"], now=1000)
        cfg = RunnerConfig(state_dir=self.root / "state")
        seen = {}

        def fake_check(_config, packet_path, *_args):
            packet = json.loads(Path(packet_path).read_text())
            seen["packet"] = packet
            return 0, {"candidates": [], "quota_resets": [], "cooldowns": []}, ""

        with patch.object(state_machine.integrations, "check_candidates", side_effect=fake_check):
            after = state_machine._handle_executing(conn, cfg, run, lambda: 1000)
        self.assertEqual(seen["packet"].get("runtime_cooldowns"), {"g-runtime": 1500})
        self.assertEqual(after["state"], "PAUSED_QUOTA")
        self.assertEqual(after["resume_after"], 1500)
        self.assertIn(1500, after["context"]["quota_resets"])

    def test_empty_recheck_ignores_unassigned_and_disabled_worker_timers(self):
        workers = [_cand("busy", group="active"), _cand("disabled", group="disabled-group"),
                   _cand("blocked", group="blocked-group")]
        ctx = {
            "task_snapshot": {"blocked_quota_groups": ["blocked-group"]},
            "disabled_profiles": ["disabled"], "candidates": workers,
            "runtime_cooldowns": {"other": 1050, "disabled-group": 1080, "blocked-group": 1090, "active": 1300},
        }
        self.assertEqual(state_machine._worker_resets(ctx, {"candidates": [], "cooldowns": []}, 1000), [1300])
        self.assertEqual(state_machine._worker_resets(ctx, {"candidates": [], "cooldowns": []}, 1300), [])

    def test_exec_quota_429_records_runtime_group_cooldown(self):
        conn = store.connect(self.root / "runner.sqlite3")
        self.addCleanup(conn.close)
        cand = _cand("worker", model="m", group="g-exec")
        run = store.create_run(
            conn, run_id="run-exec-429", plan_id="p", task_id="t",
            repo_root=str(self.root), base_sha="a" * 40, max_retries=2,
            context={
                "task_snapshot": {"goal": "g", "write_paths": ["a.py"], "acceptance": ["ok"], "verification": []},
                "selector_input": {"goal": "g", "acceptance": ["ok"], "required_tools": ["repository", "shell"]},
                "catalog_path": str(self.root / "catalog.json"),
                "candidates": [cand],
                "candidate_order": ["worker"],
                "active_candidate_idx": 0,
            }, now=1000)
        for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
            run = store.commit_step(conn, run["run_id"], next_state=st, reason="fixture",
                                    context=run["context"], now=1000)
        cfg = RunnerConfig(state_dir=self.root / "state")
        quota_res = CliResult(status="quota_429", exit_code=1, session_id=None,
                              stdout_log_path="", stderr_log_path="", error_detail="429",
                              retry_after_sec=60, structured_output=None)
        with patch.object(state_machine, "run_cli", return_value=quota_res), \
             patch.object(state_machine.integrations, "check_candidates",
                          return_value=(0, {"candidates": [cand], "quota_resets": []}, "")):
            after = state_machine._handle_executing(conn, cfg, run, lambda: 1000)
        self.assertEqual(after["state"], "PAUSED_QUOTA")
        self.assertEqual(after["context"]["runtime_cooldowns"], {"g-exec": 1060})
        self.assertIn(1060, after["context"]["quota_resets"])

    def test_stored_assignment_cooling_pauses_and_rechecks_same_assignment(self):
        conn = store.connect(self.root / "runner.sqlite3")
        self.addCleanup(conn.close)
        ctx = {
            "task_snapshot": {"goal": "g", "write_paths": ["a.py"], "resources": [],
                              "acceptance": ["ok"], "verification": []},
            "selector_input": {"task_id": "task-1", "goal": "g", "acceptance": ["ok"],
                               "required_tools": ["repository", "shell"]},
            "catalog_path": str(self.root / "catalog.json"),
            "selector_state_path": str(self.root / "selector.sqlite3"),
            "candidates": [], "active_candidate_idx": 0,
            "blocked_quota_groups": [], "disabled_profiles": [], "quota_resets": [],
        }
        run = store.create_run(
            conn, run_id="run-stored-cool", plan_id="p", task_id="task-1",
            repo_root=str(self.root), base_sha="a" * 40, max_retries=2, context=ctx, now=1000)
        run = store.commit_step(conn, run["run_id"], next_state="PLAN_VALIDATED",
                                 reason="fixture", context=run["context"], now=1000)
        cfg = RunnerConfig(state_dir=self.root / "state")
        cooling = {"task_id": "task-1", "status": "unavailable",
                   "reason_codes": ["stored_assignment_cooling"], "quota_resets": [1500]}
        with patch.object(state_machine.integrations, "recommend_model",
                          return_value=(2, cooling, "")):
            paused = state_machine._handle_plan_validated(conn, cfg, run, lambda: 1000)
        self.assertEqual(paused["state"], "PAUSED_QUOTA")
        self.assertEqual(paused["resume_after"], 1500)
        self.assertEqual(paused["context"]["paused_from_state"], "PLAN_VALIDATED")

        selected = _cand("worker", model="m", group="g")
        assigned = {"task_id": "task-1", "status": "assigned", "selection": selected,
                    "fallbacks": [], "candidate_order": ["worker"], "assessment": {}}
        with patch.object(state_machine.integrations, "recommend_model",
                          return_value=(0, assigned, "")):
            resumed = state_machine.resume_run(conn, cfg, run["run_id"], now_fn=lambda: 1500)
        transitions = conn.execute(
            "SELECT from_state, to_state FROM transition_events WHERE run_id = ? ORDER BY seq",
            (run["run_id"],),
        ).fetchall()
        pairs = [(row["from_state"], row["to_state"]) for row in transitions]
        self.assertIn(("PLAN_VALIDATED", "PAUSED_QUOTA"), pairs)
        self.assertIn(("PAUSED_QUOTA", "PLAN_VALIDATED"), pairs)
        self.assertIn(("PLAN_VALIDATED", "MODEL_SELECTED"), pairs)
        self.assertEqual(resumed["state"], "PAUSED_APPROVAL")

    def test_verifier_selector_cooldowns_hand_off_to_paused_quota(self):
        conn = store.connect(self.root / "runner.sqlite3")
        self.addCleanup(conn.close)
        spec = {"role": "code-reviewer", "strategy": "standard", "read_only": True,
                "resources": [], "required": True,
                "selection": {"required_tools": ["shell"], "allowed_tiers": [3]}}
        ctx = {
            "task_snapshot": {"goal": "g", "acceptance": ["ok"], "write_paths": ["a.py"]},
            "verification_specs": [spec],
            "verification_roles": ["code-reviewer"],
            "verification_results": {},
            "verification_preflight_invalidated": True,
            "blocked_quota_groups": [], "disabled_profiles": [], "quota_resets": [],
            "candidates": [],
        }
        run = store.create_run(
            conn, run_id="run-verifier-cool", plan_id="p", task_id="t",
            repo_root=str(self.root), base_sha="a" * 40, max_retries=2, context=ctx, now=1000)
        for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "VERIFYING"):
            run = store.commit_step(conn, run["run_id"], next_state=st, reason="fixture",
                                    context=run["context"], now=1000)
        cfg = RunnerConfig(state_dir=self.root / "state")
        response = {"candidates": [], "cooldowns": [
            {"id": "verifier-1", "quota_group": "g-ver", "until": 1500}]}
        with patch.object(state_machine.integrations, "verifier_candidates",
                          return_value=(0, response, "")):
            after = state_machine._handle_verifying(conn, cfg, run, lambda: 1000)
        self.assertEqual(after["state"], "PAUSED_QUOTA")
        self.assertEqual(after["resume_after"], 1500)
        self.assertIn(1500, after["context"]["quota_resets"])


if __name__ == "__main__":
    unittest.main()
