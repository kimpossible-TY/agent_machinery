"""Exercise the three production entry points against one offline catalog."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

from omb_runner import state_machine as runner

ROOT = Path(__file__).resolve().parents[2]
with patch.object(sys, "path", [str(ROOT / "model-selector/src"), str(ROOT / "math-runner/src"), *sys.path]):
    from math_runner import selector, state_machine as math_runner
    from model_selector import core


def profile(pid, **overrides):
    # Fixtures carry verified-readiness evidence, matching the catalog
    # flag ``require_verified_math_profiles`` exercised below.
    return dict({"id": pid, "executor": "codex", "model": "fixture", "effort": "high",
                 "environment": "local", "quota_group": pid, "tools": ["repository", "shell"],
                 "capability_tier": 3, "availability": "available", "priority": 1, "usage_rank": 1,
                 "latency_rank": 1, "verified_availability": True}, **overrides)


class SelectionPolicyTest(IsolatedRunnerTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / "catalog.json"
        self.ready = self.root / "verified.json"
        self.task = {"task_id": "fixture", "goal": "fixture", "environment": "local",
                     "required_tools": ["repository", "shell"], "blocked_quota_groups": ["cooling"]}

    def catalog(self, *profiles):
        data = {"profiles": profiles, "require_verified_math_profiles": True}
        self.path.write_text(json.dumps(data), encoding="utf-8")
        rows = {p["id"]: {"availability": "available", "verified_by": "operator", "verified_at": 90}
                for p in profiles if p.get("availability") == "available"}
        self.ready.write_text(json.dumps({"schema_version": 1, "updated_at": 90, "profiles": rows, "quota_groups": {}}))
        self.ready.chmod(0o600)
        return json.loads(self.path.read_text(encoding="utf-8"))

    def math(self, **kwargs):
        kwargs.setdefault("readiness_path", str(self.ready))
        return selector.resolve_routing_candidates(
            selector.MathRunnerConfig(), run_dir=self.root, catalog_path=str(self.path), now=100,
            target_file="fixture.typ", scope={"mode": "subsection", "subsection_ids": ["S01"]},
            has_authoring_prompt=False, blocked_quota_groups=["cooling"], **kwargs,
        )

    def review(self):
        return runner._select_review_only_candidates({"catalog_path": str(self.path)}, self.task)

    def test_standalone_copies_match_owner(self):
        subprocess.run([sys.executable, str(ROOT / "model-selector/tools/sync_selection_policy.py"), "--check"],
                       check=True)

    def test_same_eligible_set_and_fallback_order(self):
        catalog = self.catalog(profile("unknown", availability="unknown"), profile("codex-sol", fallback_only=True),
                               profile("cloud", environment="cloud"), profile("no-shell", tools=["repository"]),
                               profile("cooling"), profile("off", availability="unavailable"), profile("primary"))
        expected = core.eligible(self.task, catalog)
        core.sort_candidates(expected, self.task, catalog)
        self.assertEqual([p["id"] for p in expected], ["primary", "codex-sol"])
        result = self.math()
        self.assertEqual(self.review(), (result["candidates"], None))
        self.assertEqual([p["id"] for p in result["candidates"]], ["primary", "codex-sol"])
        for key in ("blocked_quota_groups", "disabled_profiles"):
            ctx = {"candidates": result["candidates"], key: ["primary"]}
            for pick in (runner._pick_next_candidate, math_runner._pick_next_candidate):
                self.assertEqual(pick(ctx), (1, result["candidates"][1]))

    def test_all_unknown_never_assigns_even_paid_fallback_or_live_hold(self):
        data = self.catalog(*(profile(str(i), availability="unknown", fallback_only=i == 8) for i in range(9)))
        self.assertEqual(core.eligible(self.task, data), [])
        self.assertEqual(self.review(), ([], None))
        self.assertEqual(self.math()["error"], "no_available_profiles")
        with patch.object(selector, "recommend_model", return_value=(2, {"status": "needs_review"}, "")):
            self.assertEqual(self.math(live_selector=True)["error"], "no_available_profiles")

    def test_pin_cannot_substitute_lower_tier_or_fallback_only(self):
        data = self.catalog(profile("primary"), profile("low", capability_tier=1),
                            profile("fallback", fallback_only=True), profile("cooling"))
        for pin in ("primary", "cooling"):
            result = core.route(dict(self.task, requested_profile=pin), data)
            routed = self.math(profile_id=pin)
            if pin == "primary":
                self.assertEqual(routed["candidates"], [result["selection"]])
                self.assertEqual(result["fallbacks"], [])
            else:
                self.assertEqual(result["status"], "unavailable")
                self.assertEqual(routed["error"], "no_available_profiles")

    def test_fail_closed_on_invalid_inputs_and_stale_assignment(self):
        self.assertEqual(self.math()["status"], "error")
        self.catalog(profile("duplicate"), profile("duplicate"))
        self.assertEqual(self.review(), ([], "review_catalog_invalid"))
        self.assertEqual(self.math()["status"], "error")
        self.catalog(profile("primary"))
        invalid = self.root / "readiness.json"
        invalid.write_text("{", encoding="utf-8")
        invalid.chmod(0o600)
        self.assertEqual(self.math(readiness_path=str(invalid))["error"], "invalid_readiness_or_catalog")
        for change, reason in (({"simulation": True}, "simulation_assignment_not_executable"),
                               ({"selection": profile("primary", model="other")}, "ineligible_selector_assignment"),
                               ({"fallbacks": [profile("stale")]}, "ineligible_selector_assignment")):
            response = {"status": "assigned", "selection": profile("primary"), **change}
            with patch.object(selector, "recommend_model", return_value=(0, response, "")):
                self.assertEqual(self.math(live_selector=True)["error"], reason)
