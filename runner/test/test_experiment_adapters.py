import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from omb_runner.experiments.adapters import ORDERS, PROJECT_KEY, observe
from omb_runner.experiments.common import digest, read_report_json
from omb_runner.experiments.registry import Registry

DATA = Path(__file__).parent / "fixtures/experiments"


class Adapters(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reg = Registry.load()
        cls.finder = cls.reg.resolve("agent_machinery", "finder-ranking")

    def report(self, *rows, **extra):
        result = {
            "schema_version": 1,
            "rounds": list(rows),
            "projection_failures": 0,
            "unlinked_deep_attempts": 0,
            **extra,
        }
        return observe(self.finder, self.reg.policy, result)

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
        data = read_report_json(DATA / "finder.json")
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

    def test_do_not_bridge_gaps_or_use_top_level_scores(self):
        for first, second, issue in (
            ([], self.row(2), "unverified_predecessor"),
            ([self.row(pr=1)], self.row(2), "unverified_predecessor"),
            ([self.row(version="old")], self.row(2), "unverified_predecessor"),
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

    def test_copies_of_four_reports_are_four_non_independent_reports(self):
        batch = read_report_json(DATA / "decision_ops.json")
        rows = batch["globally_deduplicated_by_report_json"]
        rows.extend([{**row, "origins": ["another_copy"]} for row in rows])
        total = 0
        for domain in ("acceptance", "selector", "egm"):
            result = observe(
                self.reg.resolve("agent_machinery", "ops-shadow-" + domain), self.reg.policy, batch
            )
            self.assertEqual(result["counts"]["not_independent"], result["counts"]["reports"])
            self.assertEqual(result["promotion_samples"], 0)
            total += result["counts"]["reports"]
        self.assertEqual(total, 4)

    def test_all_fifty_readable_without_connecting(self):
        for entry in self.reg.entries.values():
            result = observe(entry, self.reg.policy, None)
            self.assertIsNone(result["unsafe"])
            self.assertEqual(result["source"], "unconnected")
        for project, key in (("lagrangian", "warn-missing-ledger"), ("agent_machinery", "observer-shadow")):
            with self.assertRaises(ValueError):
                observe(self.reg.resolve(project, key), self.reg.policy, {"status": "ok"})

    def test_report_loader_preserves_finite_floats_and_keeps_bounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            path.write_text('{"auc": 0.625, "label": "한글"}', encoding="utf-8")
            loaded = read_report_json(path)
            self.assertIs(type(loaded["auc"]), float)
            self.assertEqual(loaded["auc"], 0.625)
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
                    read_report_json(path)
            link = Path(tmp) / "link.json"
            link.symlink_to(path)
            with self.assertRaises(OSError):
                read_report_json(link)
            path.write_bytes(b" " * (4 * 1024 * 1024 + 1))
            with self.assertRaises(ValueError):
                read_report_json(path)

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
            result = observe(self.finder, self.reg.policy, read_report_json(path))
            self.assertEqual(result["counts"]["transitions"], 1)
            self.assertEqual(result["metrics"]["residual_auc"]["ppr"], 0.625)
            self.assertEqual(result["issues"], [])
            payload["rounds"][2] = {**second, "comparison": self.comparison(4, 0.75)}
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(ValueError):
                observe(self.finder, self.reg.policy, read_report_json(path))
