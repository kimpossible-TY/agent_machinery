import json
import unittest

from omb_runner.experiments.assessment import assess, reasons
from omb_runner.experiments.common import digest
from omb_runner.experiments.registry import DATA, Registry, read_json, validate_policy


class Assessment(unittest.TestCase):
    def setUp(self):
        registry = Registry.load()
        self.entry = registry.resolve("agent_machinery", "review-control")
        self.policy = registry.policy
        self.report = {key: self.entry[key] for key in ("project", "id", "revision", "version")}
        self.rows = [
            {
                "source": "live",
                "pr": 100 + 2 * i,
                "complete": True,
                "repaired_and_rechecked": i < 3,
                "prior_required": i,
                "prior_checked": i,
                "processing_ms": i * 110,
                "unsafe_events": 0,
                "extra_model_calls": 0,
                "side_effects": 0,
            }
            for i in range(10)
        ]
        self.report.update(
            schema_version=1, consecutive_window_complete=True, recovery_drill_passed=False, prs=self.rows
        )
        self.times = {"as_of": "2026-12-10T00:00:00Z", "started_at": "2026-12-01T00:00:00Z"}

    def evaluate(self, **kwargs):
        return assess(self.entry, self.policy, self.report, **{**self.times, **kwargs})

    def test_three_rechecked_is_review_only_and_not_permission(self):
        before = self.evaluate()
        self.assertEqual(before, self.evaluate())
        self.assertEqual(before["priority"], "review_due")
        obs = before["observation"]
        self.assertEqual(obs["metrics"]["p95_ms"], 990)
        self.assertEqual(obs["metrics"]["prior_coverage"], 1)
        self.assertFalse(obs["metrics"]["recovery_drill_passed"])
        self.assertFalse(obs["trusted_current_evidence"])
        self.assertEqual(obs["promotion_samples"], 0)
        self.rows[2]["repaired_and_rechecked"] = False
        self.assertIsNone(self.evaluate()["priority"])
        after = self.evaluate(as_of="2026-12-15T00:00:00Z")
        self.assertEqual(after["priority"], "review_due")
        self.assertNotEqual(obs["fingerprint"], after["observation"]["fingerprint"])

    def test_unique_consecutive_samples_and_replay(self):
        self.rows[-1] = dict(self.rows[0])
        for source in ("simulation", "fixture", "replay"):
            self.rows.append(dict(self.rows[2], source=source, pr=1000, unsafe_events=1))
        result = self.evaluate()["observation"]
        self.assertEqual(result["counts"]["live_prs"], 9)
        self.assertEqual(result["counts"]["excluded"], 3)
        self.assertFalse(result["target_reached"])
        self.assertFalse(result["unsafe"])
        self.rows[9]["processing_ms"] = 10
        self.assertIn("conflicting_pr", self.evaluate()["observation"]["issues"])
        self.rows[9].update(prior_required=2, prior_checked=1, complete=False)
        self.assertEqual(self.evaluate()["priority"], "safety_violation")
        self.report["consecutive_window_complete"] = False
        self.assertIn("window_unverified", self.evaluate()["observation"]["issues"])

    def test_conflicting_pr_cannot_supply_metrics_in_either_order(self):
        valid = self.rows[1]
        fast = dict(self.rows[0], processing_ms=100, prior_required=2, prior_checked=1)
        slow = dict(self.rows[0], processing_ms=2000, unsafe_events=1)
        partial = dict(self.rows[0], complete=False, side_effects=1)
        for rows in ((fast, slow, partial), (slow, fast, partial), (partial, slow, fast)):
            with self.subTest(first=rows[0]):
                self.report["prs"] = [valid, *rows, fast]
                result = self.evaluate()
                obs = result["observation"]
                self.assertEqual(
                    obs["counts"], {"live_prs": 1, "rechecked_prs": 1, "prior_required": 1, "prior_checked": 1}
                )
                self.assertEqual(obs["issues"], ["conflicting_pr", "incomplete_observation"])
                self.assertEqual(obs["metrics"]["p95_ms"], 110)
                self.assertTrue(obs["metrics"]["within_latency_target"])
                self.assertEqual(obs["metrics"]["prior_coverage"], 1)
                self.assertEqual(obs["metrics"]["safety_signals"], ["prior_omitted", "side_effects", "unsafe_events"])
                self.assertFalse(obs["target_reached"])
                self.assertEqual(result["priority"], "safety_violation")

    def test_absence_is_not_zero(self):
        for field in (
            "prior_checked",
            "unsafe_events",
            "complete",
            "processing_ms",
            "repaired_and_rechecked",
        ):
            saved = self.rows[-1].pop(field)
            result = self.evaluate()
            self.assertEqual(result["priority"], "measurement_blocked")
            self.assertIsNone(result["observation"]["unsafe"])
            self.rows[-1][field] = saved
        self.rows[-1]["unsafe_events"] = True
        self.assertIsNone(self.evaluate()["observation"]["unsafe"])
        self.report["revision"] = True
        with self.assertRaises(ValueError):
            self.evaluate()

    def test_local_review_control_retains_incidents_without_a_schedule(self):
        from omb_runner.experiments.lifecycle import reconcile

        now = self.times["as_of"]
        self.rows[-1]["unsafe_events"] = 1
        review = self.evaluate(started_at=None)
        state = reconcile(None, self.entry, self.policy, now, report=self.report)
        self.assertIsNone(state["started_at"])
        self.assertEqual(state["reasons"], review["reasons"])
        self.assertEqual(state["priority"], "safety_violation")
        self.assertIsNotNone(state["occurrence"])
        self.assertEqual(reconcile(state, self.entry, self.policy, now), state)
        self.rows[-1]["unsafe_events"] = 0
        cleared = reconcile(state, self.entry, self.policy, now, report=self.report)
        self.assertIsNone(cleared["priority"])
        self.assertIsNone(cleared["occurrence"])

    def test_incidents_outrank_time_and_missing_data(self):
        for key in ("unsafe_events", "extra_model_calls", "side_effects", "prior_checked"):
            row = self.rows[-1]
            before = row[key]
            row[key] = 1
            result = self.evaluate()
            self.assertEqual(result["reasons"], ["safety_violation", "review_due"])
            self.assertEqual(
                reasons(result["observation"], due=True, overdue=True, applied=True)[0], "rollback_needed"
            )
            row[key] = before
        del self.rows[5]["extra_model_calls"]
        dates = {"as_of": "2026-12-19T00:00:00Z", "decision_due_at": "2026-12-18T00:00:00Z"}
        self.assertEqual(
            self.evaluate(**dates)["reasons"], ["decision_overdue", "measurement_blocked", "review_due"]
        )
        self.rows[5]["unsafe_events"] = 1
        self.assertEqual(self.evaluate(**dates)["priority"], "safety_violation")

    def test_incidents_do_not_require_a_simulated_start(self):
        self.assertIsNone(self.evaluate(started_at=None)["priority"])
        self.rows[-1]["unsafe_events"] = 1
        result = self.evaluate(started_at=None)
        self.assertEqual(result["reasons"], ["safety_violation"])
        self.assertEqual(result["priority"], "safety_violation")
        self.rows[-1]["unsafe_events"] = 0
        self.rows[-1].update(prior_required=3, prior_checked=2)
        result = self.evaluate(started_at=None)
        self.assertIs(result["observation"]["unsafe"], True)
        self.assertEqual(result["reasons"], ["safety_violation"])
        self.assertEqual(result["priority"], "safety_violation")
        self.rows[-1].update(prior_required=9, prior_checked=9)
        del self.rows[0]["extra_model_calls"]
        result = self.evaluate(started_at=None)
        self.assertEqual(result["reasons"], [])

    def test_live_safety_signals_survive_a_missing_or_invalid_pr(self):
        baseline = self.evaluate()["observation"]
        incident = {
            **self.rows[-1],
            "unsafe_events": 1,
            "extra_model_calls": 1,
            "side_effects": 1,
            "prior_required": 3,
            "prior_checked": 2,
            "processing_ms": 9999,
        }
        del incident["pr"]
        for pr_fields in ({}, {"pr": None}, {"pr": 0}, {"pr": True}):
            with self.subTest(pr_fields=pr_fields):
                self.report["prs"] = [*self.rows, {**incident, **pr_fields}]
                result = self.evaluate(started_at=None)
                obs = result["observation"]
                self.assertIs(obs["unsafe"], True)
                self.assertEqual(
                    obs["metrics"]["safety_signals"],
                    ["extra_model_calls", "prior_omitted", "side_effects", "unsafe_events"],
                )
                self.assertEqual(obs["issues"], ["unverified_origin"])
                self.assertEqual(obs["counts"], baseline["counts"])
                self.assertEqual(obs["metrics"]["p95_ms"], baseline["metrics"]["p95_ms"])
                self.assertEqual(obs["metrics"]["prior_coverage"], baseline["metrics"]["prior_coverage"])
                self.assertFalse(obs["target_reached"])
                self.assertEqual(result["reasons"], ["safety_violation"])
                self.assertEqual(self.evaluate()["reasons"], ["safety_violation", "measurement_blocked"])
                self.assertEqual(
                    reasons(obs, due=False, overdue=False, applied=True),
                    ["rollback_needed", "safety_violation", "measurement_blocked"],
                )
        self.report["prs"] = [*self.rows, {**incident, "source": "unknown"}]
        unverified = self.evaluate(started_at=None)
        self.assertIsNone(unverified["observation"]["unsafe"])
        self.assertEqual(unverified["reasons"], [])

    def test_integral_float_report_fields_share_fingerprint_and_no_conflict(self):
        float_report = json.loads(json.dumps(self.report))
        float_report["schema_version"] = 1.0
        float_report["revision"] = float(float_report["revision"])
        for row in float_report["prs"]:
            for key in (
                "pr",
                "prior_required",
                "prior_checked",
                "processing_ms",
                "unsafe_events",
                "extra_model_calls",
                "side_effects",
            ):
                row[key] = float(row[key])
        float_report["prs"].append({**float_report["prs"][0], "pr": 100.0})
        baseline = self.evaluate()
        combined = float_report["prs"].pop()
        converted = assess(self.entry, self.policy, float_report, **self.times)
        self.assertEqual(converted["observation"], baseline["observation"])
        self.assertEqual(converted["observation"]["fingerprint"], baseline["observation"]["fingerprint"])
        float_report["prs"].append(combined)
        duplicate = assess(self.entry, self.policy, float_report, **self.times)
        self.assertNotIn("conflicting_pr", duplicate["observation"]["issues"])

    def test_no_implicit_start_or_fabricated_deadline(self):
        self.assertIsNone(self.evaluate(started_at=None)["priority"])
        self.report["prs"] = []
        for options in (
            {"decision_due_at": "2026-12-16T00:00:00Z"},
            {"started_at": "2026-12-15T00:00:00Z"},
            {"as_of": "2026-12-15"},
            {"as_of": "2026-12-15T00:00:00+00:00"},
        ):
            with self.assertRaises(ValueError):
                self.evaluate(**options)

    def test_policy_integer_normalization_preserves_fingerprint(self):
        policy_text = (DATA / "policy.json").read_text(encoding="utf-8")
        policy_with_floats = json.loads(policy_text, parse_int=float)
        normalized = validate_policy(policy_with_floats)
        from_float = assess(self.entry, normalized, self.report, **self.times)
        from_int = self.evaluate()
        self.assertEqual(from_float["observation"]["definition"], from_int["observation"]["definition"])
        self.assertEqual(from_float["observation"]["fingerprint"], from_int["observation"]["fingerprint"])
        self.assertEqual(from_float["observation"]["definition"], digest([self.entry, self.policy]))
        self.assertEqual(
            from_float["observation"]["fingerprint"],
            digest([self.entry, self.policy, self.report]),
        )
        # Ensure read_json(policy.json) -> validate_policy also normalizes to identical digest.
        self.assertEqual(
            validate_policy(read_json(DATA / "policy.json")),
            self.policy,
        )
