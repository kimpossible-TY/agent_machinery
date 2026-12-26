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
    def test_verifier_candidates_forwards_protected_strategy_worker_and_codebase(self):
        captured = {}

        def fake(argv, **kw):
            captured["argv"] = argv
            return 0, {"candidates": []}, ""

        cfg = RunnerConfig(state_dir=Path(tempfile.mkdtemp()))
        catalog = Path(tempfile.mkdtemp()) / "catalog.json"
        catalog.write_text(json.dumps({"profiles": [
            {"id": "worker-1", "model": "worker-model", "family": "fam-a"}]}))
        ctx = {
            "catalog_path": str(catalog),
            "merge_candidate": {"candidate_sha": "x"},
            "candidates": [_cand("worker-1", model="worker-model")],
            "last_exec_profile_id": "worker-1",
            "task_snapshot": {"routing_intent": "math"},
        }
        spec = {"role": "code-reviewer", "strategy": "code-review-deep",
                "selection": {"required_tools": ["shell"], "allowed_tiers": [3]},
                "codebase_required_jobs": ["check-docs"]}
        with patch.object(integrations, "_run_json_tool", side_effect=fake):
            integrations.verifier_candidates(cfg, ctx, spec)
        argv = captured["argv"]
        for expected in (["--protected-merge"], ["--strategy", "code-review-deep"],
                         ["--worker-profile", "worker-1"], ["--worker-model", "worker-model"],
                         ["--worker-family", "fam-a"], ["--routing-intent", "math"],
                         ["--codebase-required-jobs"]):
            self.assertTrue(any(argv[i:i+len(expected)] == expected for i in range(len(argv))),
                            f"missing {expected} in {argv}")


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


if __name__ == "__main__":
    unittest.main()
