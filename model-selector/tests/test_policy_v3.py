import copy
import json
from pathlib import Path
import tempfile
import unittest

from model_selector.cli import recommend
from model_selector.core import route

ROOT = Path(__file__).resolve().parents[1] / "examples"


class PolicyV3Tests(unittest.TestCase):
    def setUp(self):
        self.task = json.loads((ROOT / "task.json").read_text())
        self.catalog = json.loads((ROOT / "catalog.json").read_text())
        self.response = json.loads((ROOT / "decision.json").read_text())
        self.answers = self.response["answers"]

    def decide(self):
        return route(self.task, self.catalog, self.response)

    def test_build_requires_cloud_including_explicit_selection(self):
        self.task.update(goal="Build the Rust workspace", acceptance=["cargo +stable build succeeds"])
        self.assertEqual(self.decide()["status"], "unavailable")
        self.task["requested_profile"] = "fast"
        self.assertEqual(self.decide()["status"], "unavailable")
        self.catalog["profiles"][0]["environment"] = "cloud"
        self.assertEqual(self.decide()["selection"]["environment"], "cloud")
        self.assertEqual(self.decide()["assessment"]["spec_status"], "not_evaluated")

    def test_gap_requires_confident_agreement_before_asking_user(self):
        self.answers["spec_sufficient"].update(noul=.5, confidence=.5)
        self.assertEqual(self.decide()["status"], "needs_review")
        self.answers["spec_sufficient"].update(noul=.1, confidence=.9)
        self.assertEqual(self.decide()["status"], "needs_review")
        self.answers["missing_retention_rule"] = dict(type="noul", noul=.9, confidence=.9)
        self.assertIn("retained", self.decide()["clarification_question"])
        self.assertEqual(self.decide()["status"], "needs_clarification")
        self.answers["spec_sufficient"]["noul"] = .95
        self.assertEqual(self.decide()["status"], "needs_review")

    def test_concentrating_same_tier_is_monotone(self):
        for peak in (.69, .70, .71):
            self.answers["complexity"].update(score=2-peak, confidence=.45,
                probabilities={"0": 0, "1": peak, "2": 1-peak, "3": 0})
            self.assertEqual(self.decide()["assessment"]["minimum_tier"], 2)

    def test_visual_uncertainty_only_blocks_when_candidate_set_changes(self):
        self.answers["needs_visual"].update(noul=.5, confidence=.5)
        self.catalog["profiles"][1]["tools"].append("gui")
        self.assertEqual(self.decide()["status"], "needs_review")
        self.task["required_tools"].append("gui")
        result = self.decide()
        self.assertEqual(result["selection"]["id"], "standard")
        self.assertTrue(result["assessment"]["requires_gui"])

    def test_same_tier_different_impact_recommends_different_verification(self):
        self.answers["complexity"].update(score=3, probabilities={"0": 0, "1": 0, "2": 0, "3": 1})
        complex_task = self.decide()["assessment"]
        self.answers["complexity"], self.answers["impact"] = self.answers["impact"], self.answers["complexity"]
        risky_task = self.decide()["assessment"]
        self.assertEqual(complex_task["minimum_tier"], risky_task["minimum_tier"])
        self.assertFalse(complex_task["independent_verification_recommended"])
        self.assertTrue(risky_task["independent_verification_recommended"])

    def test_cache_filters_cooldown_and_downgraded_fallback_without_reassignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.sqlite3"
            original = recommend(self.task, self.catalog, self.response, state)
            self.assertEqual(original["fallbacks"][0]["id"], "deep")
            for field, value in (("availability", "unavailable"), ("capability_tier", 1)):
                catalog = copy.deepcopy(self.catalog)
                catalog["profiles"][2][field] = value
                resumed = recommend(self.task, catalog, None, state)
                self.assertEqual(resumed["selection"], original["selection"])
                self.assertEqual(resumed["fallbacks"], [])
            self.assertEqual(recommend(self.task, self.catalog, None, state)["fallbacks"], original["fallbacks"])
