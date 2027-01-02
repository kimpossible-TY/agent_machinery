import hashlib
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from omb_runner.experiments.adapters import ORDERS, PROJECT_KEY, observe
from omb_runner.experiments.assessment import assess
from omb_runner.experiments.common import digest
from omb_runner.experiments.registry import Registry, read_json

DATA = Path(__file__).parent / "fixtures/experiments"


class Adapters(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reg = Registry.load()
        cls.finder = cls.reg.resolve("agent_machinery", "finder-ranking")

    def payload(self, *rows, **extra):
        return {
            "schema_version": 1,
            "rounds": list(rows),
            "projection_failures": 0,
            "unlinked_deep_attempts": 0,
            **extra,
        }

    def report(self, *rows, **extra):
        return observe(self.finder, self.reg.policy, self.payload(*rows, **extra))

    def row(self, i=1, **extra):
        result = {
            "id": i,
            "previous_id": i - 1 if i > 1 else None,
            "pr": 14,
            "project_key": PROJECT_KEY,
            "status": "complete",
            "version": self.finder["version"],
            "measurement_error": None,
            "plan_status": "baseline" if i == 1 else "ranked",
        }
        if i > 1:
            result["comparison"] = self.comparison(3, 0.5)
        return {**result, **extra}

    def comparison(self, n, auc):
        return {"anchors": n, "orders": {k: {"residual_anchors": n, "residual_auc": auc} for k in ORDERS}}

    def test_archive_cannot_be_linked(self):
        data = read_json(DATA / "finder.json")
        data["rounds"].append(dict(data["rounds"][0]))
        result = observe(self.finder, self.reg.policy, data)
        for key in ("complete", "tokenizer_unavailable", "no_plan", "no_predecessor"):
            self.assertEqual(result["counts"][key], 3)
        self.assertEqual(result["counts"]["transitions"], 0)
        self.assertIsNone(result["metrics"]["residual_auc"])
        self.assertFalse(result["target_reached"])

    def test_baseline_and_repeated_heads(self):
        row = self.row()
        retry = self.row(2)
        del retry["comparison"]
        result = self.report(row, retry, selection_notes={"repeated_heads": 1})
        self.assertEqual(result["issues"], [])
        self.assertFalse(result["target_reached"])
        self.assertEqual(result["counts"]["export_repeated_heads"], 1)
        self.assertEqual(result["counts"]["not_scored"], 1)

    def test_first_transfer_empty_denominator_and_weighted_auc(self):
        first = self.row()
        second = self.row(2, comparison=self.comparison(0, None))
        result = self.report(first, second, second)
        self.assertEqual(result["counts"]["transitions"], 1)
        self.assertTrue(result["target_reached"])
        self.assertIsNone(result["metrics"]["residual_auc"])
        third = self.row(3)
        fourth = self.row(4, comparison=self.comparison(1, 1))
        result = self.report(fourth, third, first, second)
        self.assertEqual(result["metrics"]["residual_auc"]["ppr"], 0.625)
        self.assertEqual(result["promotion_samples"], 0)

    def test_export_unresolved_anchors_distinguish_an_empty_comparison_from_a_gap(self):
        # The v1 exporter can emit the same empty comparison whether no finding
        # was reported or a finding had no representative file.
        rows = (self.row(), self.row(2, comparison=self.comparison(0, None)))
        dates = {"as_of": "2026-12-26T00:00:00Z", "started_at": "2026-12-25T00:00:00Z"}
        for notes, issues, priority in (
            ({}, [], "review_due"),
            ({"unresolved": 0}, [], "review_due"),
            ({"external_anchor": 1}, [], "review_due"),
            ({"unresolved": 1}, ["unresolved_anchors"], "measurement_blocked"),
        ):
            with self.subTest(notes=notes):
                evaluated = assess(self.finder, self.reg.policy, self.payload(*rows, selection_notes=notes), **dates)
                result = evaluated["observation"]
                self.assertEqual(result["counts"].get("export_unresolved"), notes.get("unresolved"))
                self.assertEqual(result["counts"]["transitions"], 1)
                self.assertEqual(result["counts"]["residual_anchors"], 0)
                self.assertIsNone(result["metrics"]["residual_auc"])
                self.assertEqual(result["issues"], issues)
                self.assertEqual(result["target_reached"], not issues)
                self.assertEqual(evaluated["reasons"], [priority])
                self.assertEqual(evaluated["priority"], priority)

    def test_export_unresolved_anchors_preserve_measured_auc_and_validate_the_count(self):
        rows = (self.row(), self.row(2), self.row(3, comparison=self.comparison(1, 1)))
        for value, expected_count, issue in (
            (Decimal("2.0"), 2, "unresolved_anchors"),
            (2147483647, 2147483647, "unresolved_anchors"),
            (2147483648, None, "measurement_gap"),
            (Decimal("1.000000000000000001"), None, "measurement_gap"),
            (-1, None, "measurement_gap"),
            (False, None, "measurement_gap"),
            ("0", None, "measurement_gap"),
            (None, None, "measurement_gap"),
        ):
            with self.subTest(value=value):
                result = self.report(*rows, selection_notes={"unresolved": value})
                self.assertEqual(result["counts"].get("export_unresolved"), expected_count)
                self.assertEqual(result["counts"]["transitions"], 2)
                self.assertEqual(result["counts"]["residual_anchors"], 4)
                self.assertEqual(result["metrics"]["residual_auc"], dict.fromkeys(ORDERS, 0.625))
                self.assertEqual(result["issues"], [issue])
                self.assertFalse(result["target_reached"])

    def test_do_not_bridge_gaps_or_use_top_level_scores(self):
        for first, second, issue in (
            ([], self.row(2), "unverified_predecessor"),
            ([self.row(pr=1)], self.row(2), "unverified_predecessor"),
            ([self.row(status="incomplete")], self.row(2), "unverified_predecessor"),
            ([self.row(project_key="other")], self.row(2), "unverified_predecessor"),
            ([], self.row(2, version="old"), "no_current_measurement"),
            ([], self.row(2, plan_status=None), "missing_plans"),
            ([], self.row(2, measurement_error="tokenizer_unavailable"), "tokenizer_unavailable"),
            ([self.row()], self.row(2, comparison=self.comparison(0, 0)), "invalid_comparison"),
            ([self.row()], self.row(2, comparison=self.comparison(2, True)), "invalid_comparison"),
        ):
            with self.subTest(issue=issue):
                result = self.report(*first, second, comparison={"transitions": 10})
                self.assertIn(issue, result["issues"])
                self.assertEqual(result["counts"]["transitions"], 0)
        with self.assertRaises(ValueError):
            self.report(self.row(), self.row(pr=22))

    def test_report_identity_is_preserved_for_equal_public_fields(self):
        batch = read_json(DATA / "decision_ops.json")
        rows = batch["globally_deduplicated_by_report_json"]
        for row in rows:
            row["origins"] = ["original"]
        totals = {}
        for domain in ("acceptance", "selector", "egm"):
            result = observe(
                self.reg.resolve("agent_machinery", "ops-shadow-" + domain), self.reg.policy, batch
            )
            self.assertEqual(result["counts"]["not_independent"], result["counts"]["reports"])
            self.assertEqual(result["promotion_samples"], 0)
            self.assertNotIn("cases", result["counts"])
            totals[domain] = (result["counts"]["reports"], result["metrics"]["cases_per_report"])
        self.assertEqual(totals["acceptance"], (1, [8]))
        self.assertEqual(totals["selector"], (2, [3, 24]))
        self.assertEqual(totals["egm"], (1, [8]))
        base = {
            "mode": "shadow",
            "domain": "acceptance",
            "status": "complete",
            "simulation": False,
            "independent": False,
            "recorded_calls": 6,
            "execution_authorized": False,
            "n": 3,
        }
        identical = {
            "globally_deduplicated_by_report_json": [
                {**base, "origins": ["first-original-json"]},
                {**base, "origins": ["second-original-json"]},
            ]
        }
        result = observe(
            self.reg.resolve("agent_machinery", "ops-shadow-acceptance"), self.reg.policy, identical
        )
        self.assertEqual(result["counts"]["reports"], 2)
        self.assertEqual(result["metrics"]["cases_per_report"], [3, 3])
        identical["globally_deduplicated_by_report_json"][0]["origins"].append("copy-location")
        result = observe(
            self.reg.resolve("agent_machinery", "ops-shadow-acceptance"), self.reg.policy, identical
        )
        self.assertEqual(result["counts"]["reports"], 2)
        self.assertEqual(result["metrics"]["cases_per_report"], [3, 3])
        identical["globally_deduplicated_by_report_json"][0]["status"] = "incomplete"
        result = observe(
            self.reg.resolve("agent_machinery", "ops-shadow-acceptance"), self.reg.policy, identical
        )
        self.assertEqual(result["metrics"]["cases_per_report"], [None, 3])

    def test_ops_requires_positive_denominators_in_report_order(self):
        batch = {
            "globally_deduplicated_by_report_json": [
                {"mode": "shadow", "domain": "selector", "status": status, "n": n}
                for status, n in (("complete", 3), ("complete", 0), ("incomplete", 4), ("complete", 24))
            ]
        }
        result = observe(self.reg.resolve("agent_machinery", "ops-shadow-selector"), self.reg.policy, batch)
        self.assertEqual(result["counts"]["reports"], 4)
        self.assertEqual(result["metrics"]["cases_per_report"], [3, None, None, 24])

    def test_archive_conflict_detects_json_type_difference(self):
        data = read_json(DATA / "finder.json")
        data["rounds"].append({**data["rounds"][0], "snapshot_matched": True})
        with self.assertRaises(ValueError):
            observe(self.finder, self.reg.policy, data)

    def test_baseline_is_recorded_with_status_and_measurement_error(self):
        skipped = self.report(self.row(status="synth_skipped"))
        self.assertEqual(skipped["counts"]["baselines"], 1)
        self.assertEqual(skipped["counts"].get("incomplete", 0), 0)
        self.assertEqual(skipped["counts"]["synth_skipped"], 1)
        self.assertEqual(skipped["issues"], [])
        unavailable = self.report(self.row(measurement_error="tokenizer_unavailable"))
        self.assertEqual(unavailable["counts"]["baselines"], 1)
        self.assertEqual(unavailable["counts"]["tokenizer_unavailable"], 1)
        self.assertIn("tokenizer_unavailable", unavailable["issues"])
        self.assertNotIn("no_current_measurement", unavailable["issues"])

    def test_incomplete_baseline_is_an_observed_round_without_measurement(self):
        result = self.report(self.row(status="incomplete"))
        self.assertEqual(result["counts"]["rounds"], 1)
        self.assertEqual(result["counts"]["incomplete"], 1)
        self.assertEqual(result["counts"].get("baselines", 0), 0)
        self.assertEqual(result["issues"], ["no_current_measurement"])

    def test_ranked_synth_skipped_round_can_be_a_predecessor_but_is_not_scored(self):
        skipped = self.row(2, status="synth_skipped")
        with_comparison = dict(skipped)
        del skipped["comparison"]
        for row in (skipped, with_comparison):
            with self.subTest(comparison="comparison" in row):
                result = self.report(self.row(), row)
                self.assertEqual(result["counts"]["synth_skipped"], 1)
                self.assertEqual(result["counts"]["transitions"], 0)
                self.assertEqual(result["counts"]["residual_anchors"], 0)
                self.assertIsNone(result["metrics"]["residual_auc"])
                self.assertFalse(result["target_reached"])
                self.assertEqual(result["issues"], ["synth_skipped"])
        result = self.report(self.row(), skipped, self.row(3))
        self.assertEqual(result["counts"]["transitions"], 1)
        self.assertTrue(result["target_reached"])

    def test_current_comparison_can_use_a_predecessor_without_a_current_plan(self):
        for status in ("complete", "synth_skipped"):
            for version, plan in ((None, None), ("old", "baseline")):
                with self.subTest(status=status, version=version):
                    prior = self.row(status=status, version=version, plan_status=plan)
                    result = self.report(prior, self.row(2))
                    self.assertEqual(result["counts"]["transitions"], 1)
                    self.assertEqual(result["counts"]["residual_anchors"], 3)
                    self.assertEqual(result["metrics"]["residual_auc"], dict.fromkeys(ORDERS, 0.5))
                    self.assertTrue(result["target_reached"])
                    self.assertEqual(result["counts"].get("disabled", 0), 1 if plan is None else 0)
                    self.assertEqual(result["issues"], [])

    def test_snapshot_mismatch_disqualifies_predecessor_across_shadow_versions(self):
        for version, plan in ((None, None), ("older", "baseline"), (self.finder["version"], "baseline")):
            for status in ("complete", "synth_skipped"):
                with self.subTest(version=version, status=status):
                    prior = self.row(status=status, version=version, plan_status=plan,
                                     measurement_error="snapshot_mismatch")
                    result = self.report(prior, self.row(2))
                    self.assertFalse(result["target_reached"])
                    self.assertEqual(result["counts"]["transitions"], 0)
                    self.assertIn("unverified_predecessor", result["issues"])
                    prior["measurement_error"] = "tokenizer_unavailable"
                    self.assertTrue(self.report(prior, self.row(2))["target_reached"])

    def test_early_review_requires_consistent_export_but_keeps_valid_scores(self):
        for rows, repeated in (
            ([self.row(3, version="older")], 0),
            ([self.row(3, version="older", project_key="other")], 0),
            ([], 1),
            ([self.row(3, comparison=None)], 0),
        ):
            with self.subTest(rows=rows, repeated=repeated):
                packet = self.payload(self.row(), self.row(2), *rows, selection_notes={"repeated_heads": repeated})
                times = dict(started_at="2026-12-01T00:00:00Z", as_of="2026-12-02T00:00:00Z")
                result = assess(self.finder, self.reg.policy, packet, **times)
                obs = result["observation"]
                self.assertEqual(obs["counts"]["transitions"], 1)
                self.assertEqual(obs["metrics"]["residual_auc"], dict.fromkeys(ORDERS, 0.5))
                self.assertFalse(obs["target_reached"])
                self.assertEqual(result["reasons"], ["measurement_blocked"])
                with self.assertRaises(ValueError):
                    assess(self.finder, self.reg.policy, packet, decision_due_at=times["as_of"], **times)

    def test_decision_strictly_follows_first_scheduled_review_unless_target_reached(self):
        start, first = "2026-12-01T00:00:00Z", "2026-12-15T00:00:00Z"
        def evaluate(deadline, *rows):
            return assess(self.finder, self.reg.policy, self.payload(self.row(), *rows),
                          started_at=start, as_of=first, decision_due_at=deadline)

        for value in ("2026-12-14T23:59:59Z", first):
            with self.subTest(value=value), self.assertRaises(ValueError):
                evaluate(value)
        for value in (None, "2026-12-15T00:00:01Z"):
            self.assertEqual(evaluate(value)["priority"], "review_due")
        self.assertEqual(evaluate("2026-12-02T00:00:00Z", self.row(2))["priority"], "decision_overdue")

    def test_missing_comparison_check_predecessor_and_repeated_heads(self):
        no_prior = self.row(2, previous_id=None)
        del no_prior["comparison"]
        result = self.report(self.row(), no_prior, selection_notes={"repeated_heads": 1})
        self.assertEqual(result["issues"], ["measurement_gap", "unverified_predecessor"])
        unexplained = self.row(2)
        del unexplained["comparison"]
        result = self.report(self.row(), unexplained)
        self.assertEqual(result["issues"], ["measurement_gap"])

    def test_export_repeats_must_account_for_omissions_across_scopes(self):
        target = self.row(2)
        del target["comparison"]
        for scope in ({"project_key": "other"}, {"pr": None}):
            prior = self.row(3, previous_id=None, plan_status="baseline", **scope)
            retry = self.row(4, **scope)
            del prior["comparison"]
            del retry["comparison"]
            for repeated, issues in ((1, ["measurement_gap"]), (2, []), (3, ["measurement_gap"])):
                with self.subTest(scope=scope, repeated=repeated):
                    result = self.report(
                        self.row(), target, prior, retry, selection_notes={"repeated_heads": repeated}
                    )
                    self.assertEqual(result["counts"]["unbound_rounds"], 2)
                    self.assertEqual(result["counts"]["export_repeated_heads"], repeated)
                    self.assertEqual(result["counts"]["not_scored"], 1)
                    self.assertEqual(result["issues"], issues)

    def test_repeated_heads_are_attributed_only_to_the_evaluated_version(self):
        # An exporter comparison proves the exporter used another Shadow version.
        baseline = self.row(1)
        omitted_evaluated = self.row(2, previous_id=1)
        del omitted_evaluated["comparison"]
        other_transition = self.row(3, previous_id=2, version="other")
        other_repeat = self.row(4, previous_id=2, version="other")
        del other_repeat["comparison"]
        mismatch = self.report(
            baseline,
            omitted_evaluated,
            other_transition,
            other_repeat,
            selection_notes={"repeated_heads": 1},
        )
        self.assertEqual(mismatch["counts"]["other_version"], 2)
        self.assertEqual(mismatch["counts"]["export_repeated_heads"], 1)
        self.assertEqual(mismatch["counts"]["not_scored"], 1)
        self.assertIn("measurement_gap", mismatch["issues"])

        # Without a comparison row, mixed versions leave the exporter version unconfirmed.
        old_ranked = self.row(2, previous_id=1, version="old")
        del old_ranked["comparison"]
        repeated_target = self.row(3, previous_id=1)
        del repeated_target["comparison"]
        ambiguous = self.report(
            baseline, old_ranked, repeated_target, selection_notes={"repeated_heads": 1}
        )
        self.assertEqual(ambiguous["counts"]["export_repeated_heads"], 1)
        self.assertEqual(ambiguous["counts"]["not_scored"], 1)
        self.assertEqual(ambiguous["issues"], ["measurement_gap"])

        # A current comparison confirms the exporter version, so only its omissions count.
        valid_transition = self.row(3, previous_id=1)
        repeated_after_transition = self.row(4, previous_id=1)
        del repeated_after_transition["comparison"]
        payload = {
            "schema_version": 1,
            "rounds": [baseline, old_ranked, valid_transition, repeated_after_transition],
            "projection_failures": 0,
            "unlinked_deep_attempts": 0,
            "selection_notes": {"repeated_heads": 1},
        }
        confirmed = self.report(
            baseline,
            old_ranked,
            valid_transition,
            repeated_after_transition,
            selection_notes={"repeated_heads": 1},
        )
        self.assertEqual(confirmed["counts"]["transitions"], 1)
        self.assertEqual(confirmed["counts"]["other_version"], 1)
        self.assertEqual(confirmed["counts"]["not_scored"], 1)
        self.assertEqual(confirmed["issues"], [])
        self.assertTrue(confirmed["target_reached"])
        evaluated = assess(
            self.finder,
            self.reg.policy,
            payload,
            as_of="2026-12-26T00:00:00Z",
            started_at="2026-12-25T00:00:00Z",
        )
        self.assertEqual(evaluated["reasons"], ["review_due"])
        self.assertEqual(evaluated["priority"], "review_due")

        # A repeated_heads value that also counts the old-version omission does not match.
        overcounted = self.report(
            baseline,
            old_ranked,
            valid_transition,
            repeated_after_transition,
            selection_notes={"repeated_heads": 2},
        )
        self.assertEqual(overcounted["issues"], ["measurement_gap"])

    def test_invalid_shadow_version_is_a_measurement_gap_not_other_version(self):
        for version in ("", " ", [], 42, True):
            for comparison in (False, True):
                with self.subTest(version=version, comparison=comparison):
                    row = self.row(3, previous_id=2, version=version)
                    if not comparison:
                        del row["comparison"]
                    evaluated = assess(
                        self.finder,
                        self.reg.policy,
                        self.payload(self.row(), self.row(2), row),
                        as_of="2026-12-26T00:00:00Z",
                        started_at="2026-12-25T00:00:00Z",
                    )
                    observation = evaluated["observation"]
                    self.assertEqual(observation["counts"].get("other_version", 0), 0)
                    self.assertEqual(observation["issues"], ["measurement_gap"])
                    self.assertEqual(evaluated["priority"], "measurement_blocked")

    def test_disabled_predecessor_is_observed_and_not_a_missing_plan(self):
        for status in ("complete", "synth_skipped"):
            with self.subTest(status=status):
                disabled = self.row(1, status=status, version=None, plan_status=None)
                transition = self.row(2)
                payload = {
                    "schema_version": 1,
                    "rounds": [disabled, transition],
                    "projection_failures": 0,
                    "unlinked_deep_attempts": 0,
                }
                result = self.report(disabled, transition)
                self.assertEqual(result["counts"]["rounds"], 2)
                self.assertEqual(result["counts"]["disabled"], 1)
                self.assertNotIn("no_plan", result["counts"])
                self.assertEqual(result["counts"]["transitions"], 1)
                self.assertTrue(result["target_reached"])
                self.assertEqual(result["issues"], [])
                evaluated = assess(
                    self.finder,
                    self.reg.policy,
                    payload,
                    as_of="2026-12-26T00:00:00Z",
                    started_at="2026-12-25T00:00:00Z",
                )
                self.assertEqual(evaluated["reasons"], ["review_due"])
                self.assertEqual(evaluated["priority"], "review_due")

    def test_repeat_count_can_be_a_subset_of_another_versions_omissions(self):
        current = self.row(2)
        old = [self.row(i, version="old") for i in (3, 4)]
        for row in (current, *old):
            del row["comparison"]
        result = self.report(self.row(), current, *old, selection_notes={"repeated_heads": 1})
        self.assertEqual(result["counts"]["not_scored"], 1)
        self.assertEqual(result["issues"], ["measurement_gap"])

    def test_comparisons_from_multiple_exporter_versions_block_assessment(self):
        for scope in ({}, {"project_key": "other"}):
            with self.subTest(scope=scope):
                export = self.payload(self.row(), self.row(2), self.row(3, version="older", **scope))
                evaluated = assess(
                    self.finder, self.reg.policy, export,
                    as_of="2026-12-26T00:00:00Z", started_at="2026-12-25T00:00:00Z",
                )
                observation = evaluated["observation"]
                self.assertEqual(observation["counts"].get("not_scored", 0), 0)
                self.assertEqual(observation["counts"]["transitions"], 1)
                self.assertEqual(observation["issues"], ["measurement_gap"])
                self.assertEqual(evaluated["priority"], "measurement_blocked")

    def test_unbound_comparison_requires_a_valid_exporter_version(self):
        baseline = self.row()
        scored = self.row(2)
        omitted = self.row(2, comparison=None)
        invalid_versions = (
            {}, {"version": ""}, {"version": " "}, {"version": []},
            {"version": 42}, {"version": True}, {"version": None},
        )
        for scope in ({"project_key": "other"}, {"pr": None}):
            for version_fields in invalid_versions:
                unbound = self.row(3, **scope)
                del unbound["version"]
                unbound.update(version_fields)
                for target, repeated in ((scored, 0), (omitted, 1)):
                    with self.subTest(scope=scope, version_fields=version_fields, repeated=repeated):
                        export = self.payload(
                            baseline, target, unbound, selection_notes={"repeated_heads": repeated}
                        )
                        evaluated = assess(
                            self.finder, self.reg.policy, export,
                            as_of="2026-12-26T00:00:00Z", started_at="2026-12-25T00:00:00Z",
                        )
                        observation = evaluated["observation"]
                        self.assertEqual(observation["counts"]["unbound_rounds"], 1)
                        self.assertEqual(observation["counts"]["transitions"], 1 - repeated)
                        self.assertEqual(observation["counts"].get("not_scored", 0), repeated)
                        self.assertEqual(observation["issues"], ["measurement_gap"])
                        self.assertEqual(evaluated["priority"], "measurement_blocked")

    def test_export_repeat_count_is_checked_without_scoped_omissions(self):
        baseline, scored = self.row(), self.row(2)
        unbound_retry = self.row(3, project_key="other", comparison=None)
        older_round = self.row(3, version="older", comparison=None)
        for rows, repeats, issues in (
            ([baseline], 1, ["measurement_gap"]),
            ([baseline, scored], 1, ["measurement_gap"]),
            ([baseline, scored, older_round], 0, []),
            ([baseline, scored, older_round], 1, ["measurement_gap"]),
            ([baseline, scored, unbound_retry], 0, ["measurement_gap"]),
            ([baseline, scored, unbound_retry], 1, []),
        ):
            with self.subTest(rows=rows, repeats=repeats):
                result = self.report(*rows, selection_notes={"repeated_heads": repeats})
                self.assertEqual(result["counts"].get("not_scored", 0), 0)
                self.assertEqual(result["issues"], issues)

    def test_selection_notes_and_repeated_heads_validation_table(self):
        base = json.dumps(self.payload(self.row(), self.row(2)), ensure_ascii=False)
        suffix_cases = [
            # (label, raw JSON field snippet, expected export_repeated_heads or missing sentinel, expected issues, expected priority)
            ("omitted", "", None, [], "review_due"),
            ("empty_notes", ', "selection_notes": {}', None, [], "review_due"),
            ("other_key_only", ', "selection_notes": {"other": "note"}', None, [], "review_due"),
            ("zero_int", ', "selection_notes": {"repeated_heads": 0}', 0, [], "review_due"),
            ("zero_float", ', "selection_notes": {"repeated_heads": 0.0}', 0, [], "review_due"),
            ("neg_zero_float", ', "selection_notes": {"repeated_heads": -0.0}', 0, [], "review_due"),
            ("one_int", ', "selection_notes": {"repeated_heads": 1}', 1, ["measurement_gap"], "measurement_blocked"),
            ("one_float", ', "selection_notes": {"repeated_heads": 1.0}', 1, ["measurement_gap"], "measurement_blocked"),
            ("max_int", ', "selection_notes": {"repeated_heads": 2147483647}', 2147483647, ["measurement_gap"], "measurement_blocked"),
            ("str_1", ', "selection_notes": {"repeated_heads": "1"}', None, ["measurement_gap"], "measurement_blocked"),
            ("str_0", ', "selection_notes": {"repeated_heads": "0"}', None, ["measurement_gap"], "measurement_blocked"),
            ("str_empty", ', "selection_notes": {"repeated_heads": ""}', None, ["measurement_gap"], "measurement_blocked"),
            ("neg_1", ', "selection_notes": {"repeated_heads": -1}', None, ["measurement_gap"], "measurement_blocked"),
            ("bool_true", ', "selection_notes": {"repeated_heads": true}', None, ["measurement_gap"], "measurement_blocked"),
            ("bool_false", ', "selection_notes": {"repeated_heads": false}', None, ["measurement_gap"], "measurement_blocked"),
            ("null", ', "selection_notes": {"repeated_heads": null}', None, ["measurement_gap"], "measurement_blocked"),
            ("over_max", ', "selection_notes": {"repeated_heads": 2147483648}', None, ["measurement_gap"], "measurement_blocked"),
            ("over_max_float", ', "selection_notes": {"repeated_heads": 2147483648.0}', None, ["measurement_gap"], "measurement_blocked"),
            ("one_sci", ', "selection_notes": {"repeated_heads": 1e0}', 1, ["measurement_gap"], "measurement_blocked"),
            ("frac_0_1", ', "selection_notes": {"repeated_heads": 0.1}', None, ["measurement_gap"], "measurement_blocked"),
            ("frac_1_ulp", ', "selection_notes": {"repeated_heads": 1.000000000000000001}', None, ["measurement_gap"], "measurement_blocked"),
            ("tiny_decimal", ', "selection_notes": {"repeated_heads": 1e-400}', None, ["measurement_gap"], "measurement_blocked"),
            ("list", ', "selection_notes": {"repeated_heads": []}', None, ["measurement_gap"], "measurement_blocked"),
            ("dict", ', "selection_notes": {"repeated_heads": {}}', None, ["measurement_gap"], "measurement_blocked"),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "finder.json"
            for name, snippet, expected_count, expected_issues, expected_priority in suffix_cases:
                with self.subTest(case=name):
                    path.write_text(base[:-1] + snippet + "}", encoding="utf-8")
                    evaluated = assess(
                        self.finder,
                        self.reg.policy,
                        read_json(path),
                        as_of="2026-12-26T00:00:00Z",
                        started_at="2026-12-25T00:00:00Z",
                    )
                    obs = evaluated["observation"]
                    if expected_count is None:
                        self.assertNotIn("export_repeated_heads", obs["counts"])
                    else:
                        self.assertIs(type(obs["counts"]["export_repeated_heads"]), int)
                        self.assertEqual(obs["counts"]["export_repeated_heads"], expected_count)
                    self.assertEqual(obs["issues"], expected_issues)
                    self.assertEqual(evaluated["priority"], expected_priority)
                    self.assertEqual(obs["target_reached"], not expected_issues)
                    self.assertEqual(
                        evaluated["reasons"], ["measurement_blocked"] if expected_issues else ["review_due"]
                    )
                    # A gap blocks early attribution without postponing the calendar review.
                    scheduled = assess(
                        self.finder, self.reg.policy, read_json(path),
                        as_of="2027-01-08T00:00:00Z", started_at="2026-12-25T00:00:00Z",
                    )
                    self.assertEqual(
                        scheduled["reasons"],
                        ["measurement_blocked", "review_due"] if expected_issues else ["review_due"],
                    )
        for bad in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(case=f"nonfinite_{bad}"):
                obs = self.report(self.row(), self.row(2), selection_notes={"repeated_heads": bad})
                self.assertNotIn("export_repeated_heads", obs["counts"])
                self.assertEqual(obs["issues"], ["measurement_gap"])

    def test_non_object_selection_notes_block_early_review_without_losing_measurement(self):
        dates = {"as_of": "2026-12-26T00:00:00Z", "started_at": "2026-12-25T00:00:00Z"}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "finder.json"
            for notes in (None, "", "notes", [], True, False, 0, 1, 0.1):
                for size, auc in ((0, None), (3, 0.5)):
                    with self.subTest(notes=notes, size=size):
                        export = self.payload(
                            self.row(), self.row(2, comparison=self.comparison(size, auc)), selection_notes=notes
                        )
                        path.write_text(json.dumps(export), encoding="utf-8")
                        report = read_json(path)
                        evaluated = assess(self.finder, self.reg.policy, report, **dates)
                        observation = evaluated["observation"]
                        self.assertNotIn("export_repeated_heads", observation["counts"])
                        self.assertNotIn("export_unresolved", observation["counts"])
                        self.assertEqual(observation["counts"]["transitions"], 1)
                        self.assertEqual(observation["counts"]["residual_anchors"], size)
                        self.assertEqual(
                            observation["metrics"]["residual_auc"], dict.fromkeys(ORDERS, auc) if size else None
                        )
                        self.assertFalse(observation["target_reached"])
                        self.assertEqual(observation["issues"], ["measurement_gap"])
                        self.assertEqual(evaluated["reasons"], ["measurement_blocked"])
                        self.assertEqual(evaluated["priority"], "measurement_blocked")
                        with self.assertRaisesRegex(ValueError, "decision deadline requires a preceding review"):
                            assess(self.finder, self.reg.policy, report, decision_due_at=dates["as_of"], **dates)

    def test_only_complete_ranked_rounds_with_valid_comparisons_identify_exporter(self):
        target = self.row(2)
        old = self.row(3, version="old")
        del target["comparison"], old["comparison"]
        for extra in (
            self.row(4, status="incomplete"),
            self.row(4, status="synth_skipped"),
            self.row(4, plan_status="baseline", previous_id=None),
            self.row(4, pr=None, comparison=None),
            self.row(4, project_key="other", comparison={}),
            self.row(4, pr=None, measurement_error="tokenizer_unavailable"),
        ):
            with self.subTest(extra=extra):
                result = self.report(self.row(), target, old, extra, selection_notes={"repeated_heads": 1})
                self.assertEqual(result["counts"]["not_scored"], 1)
                self.assertIn("measurement_gap", result["issues"])

    def test_null_comparison_is_included_in_report_wide_omissions(self):
        scored = self.row(2)
        omitted = self.row(3)
        del omitted["comparison"]
        unbound = self.row(4, pr=None, comparison=None)
        for target in (omitted, {**omitted, "comparison": None}):
            for repeated, issues in ((1, ["measurement_gap"]), (2, [])):
                with self.subTest(comparison_present="comparison" in target, repeated=repeated):
                    result = self.report(
                        self.row(), scored, target, unbound, selection_notes={"repeated_heads": repeated}
                    )
                    self.assertEqual(result["counts"]["transitions"], 1)
                    self.assertEqual(result["counts"]["not_scored"], 1)
                    self.assertEqual(result["issues"], issues)

    def test_errors_in_rounds_without_current_measurement_do_not_block_review(self):
        for prior in (
            self.row(1, version=None, plan_status=None),
            self.row(1, version="old"),
            self.row(3, status="incomplete", plan_status="baseline", previous_id=None),
        ):
            prior.pop("comparison", None)
            prior["measurement_error"] = "tokenizer_unavailable"
            with self.subTest(prior=prior):
                rows = [prior, self.row(2)] if prior["id"] == 1 else [self.row(), self.row(2), prior]
                report = assess(
                    self.finder, self.reg.policy, self.payload(*rows),
                    as_of="2026-12-26T00:00:00Z", started_at="2026-12-25T00:00:00Z",
                )
                observation = report["observation"]
                self.assertEqual(observation["counts"]["tokenizer_unavailable"], 1)
                self.assertEqual(observation["counts"]["transitions"], 1)
                self.assertEqual(observation["metrics"]["residual_auc"], dict.fromkeys(ORDERS, 0.5))
                self.assertEqual(report["reasons"], ["review_due"])
                self.assertEqual(report["priority"], "review_due")

    def test_absent_plan_fields_are_not_explicitly_disabled(self):
        for plan_fields in ({"version": None}, {"plan_status": None}, {"plan_status": "baseline"}, {}):
            with self.subTest(plan_fields=plan_fields):
                prior = self.row()
                del prior["plan_status"], prior["version"]
                prior.update(plan_fields)
                result = self.report(prior, self.row(2))
                self.assertEqual(result["counts"]["transitions"], 1)
                self.assertEqual(result["counts"].get("disabled", 0), 0)
                self.assertEqual(result["counts"]["no_plan"], 1)
                self.assertEqual(result["issues"], ["missing_plans"])

    def test_integral_report_numbers_are_normalized_consistently(self):
        row = self.row(1.0, id=1.0, pr=14.0)
        row["previous_id"] = None
        payload = {
            "schema_version": 1.0,
            "projection_failures": 0.0,
            "unlinked_deep_attempts": 0.0,
            "rounds": [row],
        }
        result = observe(self.finder, self.reg.policy, payload)
        self.assertEqual(result["counts"]["baselines"], 1)
        self.assertEqual(result["issues"], [])
        with self.assertRaises(ValueError):
            observe(self.finder, self.reg.policy, {**payload, "schema_version": 1.5})
        batch = read_json(DATA / "decision_ops.json")
        batch["globally_deduplicated_by_report_json"][0]["n"] = 8.0
        result = observe(
            self.reg.resolve("agent_machinery", "ops-shadow-acceptance"), self.reg.policy, batch
        )
        self.assertEqual(result["metrics"]["cases_per_report"], [8])
        self.assertIs(type(result["metrics"]["cases_per_report"][0]), int)

    def test_all_registered_entries_readable_without_connecting(self):
        for entry in self.reg.entries.values():
            result = observe(entry, self.reg.policy, None)
            self.assertIsNone(result["unsafe"])
            self.assertEqual(result["source"], "unconnected")
        for project, key in (("lagrangian", "warn-missing-ledger"), ("agent_machinery", "observer-shadow")):
            with self.assertRaises(ValueError):
                observe(self.reg.resolve(project, key), self.reg.policy, {"status": "ok"})

    def test_report_loader_preserves_exact_decimals_and_keeps_bounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            path.write_text('{"auc": 0.625, "label": "한글"}', encoding="utf-8")
            loaded = read_json(path)
            self.assertIs(type(loaded["auc"]), Decimal)
            self.assertEqual(loaded["auc"], Decimal("0.625"))
            expected_raw = json.dumps(
                {"label": "한글", "auc": 0.625},
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
                allow_nan=False,
            )
            self.assertEqual(digest(loaded), hashlib.sha256(expected_raw.encode()).hexdigest())
            self.assertEqual(digest({"b": 1, "a": "가"}), digest({"a": "가", "b": 1}))
            for bad in (float("nan"), float("inf")):
                with self.assertRaises(ValueError):
                    digest({"auc": bad})
            for raw in (
                '{"a": 1, "a": 2}',
                '{"auc": NaN}',
                '{"auc": Infinity}',
                '{"auc": 1e999}',
                '{"auc": 1.7976931348623158e308}',
            ):
                path.write_text(raw, encoding="utf-8")
                with self.subTest(raw=raw), self.assertRaises(ValueError):
                    read_json(path)
            link = Path(tmp) / "link.json"
            link.symlink_to(path)
            with self.assertRaises(OSError):
                read_json(link)
            path.write_bytes(b" " * (4 * 1024 * 1024 + 1))
            with self.assertRaises(ValueError):
                read_json(path)

    def test_file_loaded_finder_fractional_auc_and_duplicate_conflict(self):
        first = self.row(note="한글")
        second = self.row(2, comparison=self.comparison(4, 0.625), note="한글")
        second_reordered = {k: second[k] for k in reversed(list(second))}
        payload = {
            "schema_version": 1,
            "projection_failures": 0,
            "unlinked_deep_attempts": 0,
            "rounds": [first, second, second_reordered],
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "finder-v1.json"
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            result = observe(self.finder, self.reg.policy, read_json(path))
            self.assertEqual(result["counts"]["transitions"], 1)
            self.assertEqual(result["metrics"]["residual_auc"]["ppr"], 0.625)
            self.assertEqual(result["issues"], [])
            payload["rounds"][2] = {**second, "comparison": self.comparison(4, 0.75)}
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(ValueError):
                observe(self.finder, self.reg.policy, read_json(path))
