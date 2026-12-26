import unittest
from copy import deepcopy

from omb_runner.experiments.adapters import ORDERS, PROJECT_KEY
from omb_runner.experiments.lifecycle import reconcile, record
from omb_runner.experiments.registry import Registry


class LocalReview(unittest.TestCase):
    start = "2026-12-04T01:00:00Z"
    due = "2026-12-18T01:00:00Z"
    later = "2026-12-24T01:00:00Z"

    def setUp(self):
        reg = Registry.load()
        self.entry = reg.resolve("agent_machinery", "finder-ranking")
        self.policy = reg.policy
        self.calendar = {
            "project": "agent_machinery",
            "zone": "Asia/Seoul",
            "holidays": ["2026-12-21"],
            "through": "2027-12-31",
        }
        self.first = {
            "id": 1,
            "previous_id": None,
            "pr": 14,
            "project_key": PROJECT_KEY,
            "measurement_error": None,
            "status": "complete",
            "version": self.entry["version"],
            "plan_status": "baseline",
        }
        self.second = {
            **self.first,
            "id": 2,
            "previous_id": 1,
            "plan_status": "ranked",
            "comparison": {
                "anchors": 2,
                "orders": {k: {"residual_anchors": 1, "residual_auc": 0.6} for k in ORDERS},
            },
        }
        self.report = {
            "schema_version": 1,
            "projection_failures": 0,
            "unlinked_deep_attempts": 0,
            "rounds": [self.first],
        }

    def tick(self, old=None, now=start, **kwargs):
        return reconcile(old, self.entry, self.policy, now, **kwargs)

    def choice(self, old, action, now=start, **kwargs):
        params = {
            "expected_sequence": old["sequence"],
            "expected_evidence": old["observation"]["fingerprint"],
            "action": action,
            "rationale": "triage",
        }
        return record(old, self.entry, self.policy, now, **{**params, **kwargs})

    def active(self):
        old = self.choice(self.tick(), "take")
        state = self.tick(old, report=self.report, start_calendar=self.calendar)
        self.assertEqual(state["sequence"], 3)
        return state

    def test_import_is_not_enrollment(self):
        initial = self.tick(report=self.report)
        self.assertIsNone(initial["started_at"])
        self.assertFalse(initial["local_owner"])
        self.assertFalse(initial["triage_due"])
        self.assertTrue(self.tick(initial, "2026-12-11T01:00:00Z")["triage_due"])
        with self.assertRaises(ValueError):
            self.tick(initial, start_calendar=self.calendar, report=self.report)
        with self.assertRaises(ValueError):
            self.choice(initial, "propose-keep")

    def test_calendar_and_precedence(self):
        active = self.active()
        self.assertEqual(active["review_at"], self.due)
        self.assertEqual(active["decision_due_at"], self.later)  # weekend + Monday holiday
        self.assertEqual(self.tick(active, report=self.report), active)
        self.assertEqual(self.tick(active, self.due)["priority"], "review_due")
        blocked = self.tick(active, self.due, missing=True)
        self.assertEqual(blocked["reasons"], ["measurement_blocked", "review_due"])
        overdue = self.tick(blocked, self.later)
        self.assertEqual(overdue["priority"], "decision_overdue")
        self.assertNotEqual(overdue["occurrence"], blocked["occurrence"])
        self.assertEqual(self.tick(overdue, self.later), overdue)
        with self.assertRaises(ValueError):
            self.tick(overdue, self.due)
        with self.assertRaises(ValueError):
            self.choice(active, "propose-keep", self.due)

    def test_occurrence_is_stable_until_cleared_then_new(self):
        blocked = self.tick(self.active(), missing=True)
        other = deepcopy(self.report)
        other["rounds"][0]["measurement_error"] = "tokenizer_unavailable"
        still = self.tick(blocked, report=other)
        self.assertGreater(still["sequence"], blocked["sequence"])
        self.assertEqual(still["occurrence"], blocked["occurrence"])
        ok = self.tick(still, report=self.report)
        self.assertIsNone(ok["occurrence"])
        self.assertNotEqual(self.tick(ok, missing=True)["occurrence"], blocked["occurrence"])

    def test_explicit_extension_once_hold_requires_follow_up(self):
        due = self.tick(self.active(), self.due)
        params = {"rationale": "insufficient-data", "until": self.later, "plan": "collect-more"}
        with self.assertRaises(ValueError):
            self.choice(due, "hold", self.due)
        extended = self.choice(due, "extend", self.due, **params)
        self.assertEqual(extended["extensions"], 1)
        self.assertIsNone(extended["priority"])
        due2 = self.tick(extended, self.later)
        params["until"] = "2026-12-30T01:00:00Z"
        with self.assertRaises(ValueError):
            self.choice(due2, "extend", self.later, **params)
        hold = self.choice(due2, "hold", self.later, **params)
        self.assertIsNone(hold["priority"])
        self.assertEqual(self.tick(hold, params["until"])["priority"], "review_due")
        self.assertEqual(self.choice(hold, "withdraw", self.later)["priority"], "review_due")

    def test_proposal_link_and_new_evidence_are_separate(self):
        active = self.active()
        with self.assertRaises(ValueError):
            self.choice(active, "propose-limited")
        self.report["rounds"].append(self.second)
        due = self.tick(active, report=self.report)
        self.assertEqual(due["priority"], "review_due")
        proposed = self.choice(due, "propose-limited", rationale="benefit")
        linked = self.choice(proposed, "link-change", change_pr=80)
        self.assertEqual(linked["link_pr"], 80)
        self.assertNotIn("applied", linked)
        self.assertIsNone(self.choice(linked, "withdraw")["link_pr"])
        stale = self.tick(linked, missing=True)
        self.assertIsNone(stale["choice"])
        self.assertIsNone(stale["link_pr"])
        with self.assertRaises(ValueError):
            self.choice(stale, "propose-keep", expected_evidence=linked["observation"]["fingerprint"])
        with self.assertRaises(ValueError):
            self.choice(stale, "approve")
        with self.assertRaises(ValueError):
            self.choice(stale, "propose-keep", expected_sequence=linked["sequence"])

    def test_reject_scope_drift_or_short_calendar(self):
        held = self.choice(self.tick(), "take")
        for override in ({"project": "other"}, {"zone": "NoZone"}, {"through": "2026-12-19"}):
            with self.assertRaises(ValueError):
                self.tick(held, report=self.report, start_calendar={**self.calendar, **override})
        for key in ("version", "revision", "project"):
            with self.assertRaises(ValueError):
                reconcile(held, {**self.entry, key: "2"}, self.policy, self.start)
