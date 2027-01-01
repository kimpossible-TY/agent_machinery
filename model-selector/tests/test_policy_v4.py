import copy
from contextlib import redirect_stderr
import io
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from model_selector import advisory, calibration, cli, core, decision
from model_selector.diagnostics import SPEC_GAP

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


def choice(label, confidence=.91):
    options = SPEC_GAP["criteria"]
    return {"type": "choice", "choice": label, "confidence": confidence,
            "probabilities": {k: confidence if k == label else (1-confidence)/(len(options)-1) for k in options}}


class PolicyV4Tests(unittest.TestCase):
    def setUp(self):
        self.task, self.catalog, self.response = [
            json.loads((EXAMPLES / f"{name}.json").read_text()) for name in ("task", "catalog", "decision")]
        self.answers = self.response["answers"]

    def route(self):
        return core.route(self.task, self.catalog, self.response)

    def test_distinguish_binary_and_each_score_axis(self):
        for key in ("spec_sufficient", "needs_visual", "complexity", "impact"):
            with self.subTest(key=key), patch.dict(self.answers[key], confidence=.1):
                result = self.route()
                self.assertEqual(result["status"], "needs_review")
                self.assertEqual(result["diagnostic"]["axes"], [key])
                self.assertNotIn("selection", result)
        for key in ("impact", "complexity"):
            self.answers[key]["probabilities"] = dict.fromkeys("0123", .25)
        self.assertEqual(self.route()["diagnostic"]["axes"], ["complexity", "impact"])
        self.answers["impact"].pop("probabilities")
        self.assertEqual(self.route()["diagnostic"]["axes"], ["impact"])

    def test_new_choice_advises_without_replacing_original_gate_or_sending_metadata(self):
        self.task.update(secret="sentinel", work_item_id="private")
        body = decision.request_body(self.task)
        self.assertEqual(body["questions"]["spec_gap"], SPEC_GAP)
        self.assertNotIn("sentinel", str(body))
        for label in SPEC_GAP["criteria"]:
            with self.subTest(label=label):
                self.answers["spec_gap"] = choice(label)
                self.answers["spec_sufficient"].update(noul=.95, confidence=.95)
                self.assertEqual(self.route()["status"], "assigned")
                self.answers["spec_sufficient"].update(noul=.1, confidence=.9)
                result = self.route()
                self.assertEqual(result["policy_version"], "4")
                self.assertEqual(result["reason_codes"], ["spec_sufficiency_uncertain"])
                self.assertEqual(result["diagnostic"]["category"], label)
                self.assertTrue(result["diagnostic"]["advisory_only"])
                self.assertNotIn("selection", result)
                self.assertEqual("suggested_question" in result["diagnostic"], label in (
                    "missing_product_requirement", "conflicting_requirements", "unverifiable_acceptance"))
        self.answers["missing_retention_rule"] = {"type": "noul", "noul": .95, "confidence": .95}
        self.assertIn("retained", self.route()["clarification_question"])
        self.answers["spec_sufficient"].update(noul=.95, confidence=.95)
        self.assertEqual(self.route()["diagnostic"]["action"], "reconcile_conflicting_answers")

    def test_missing_untrusted_and_low_confidence_advice_never_promotes_a_hold(self):
        self.answers["spec_sufficient"].update(noul=.45, confidence=.55)
        self.assertEqual(self.route()["diagnostic"]["category"], "unclear")
        valid = choice("missing_product_requirement")
        for answer in (None, [], {}, choice("missing_product_requirement", .55), dict(valid, confidence=True),
                       dict(valid, choice="private data"), dict(valid, probabilities={"unknown": 1}),
                       dict(valid, confidence=float("nan")), dict(valid, confidence=.99)):
            with self.subTest(answer=answer):
                self.answers["spec_gap"] = answer
                result = self.route()
                self.assertEqual(result["status"], "needs_review")
                self.assertEqual(result["diagnostic"]["category"], "unclear")
                self.assertNotIn("suggested_question", result["diagnostic"])
                self.assertNotIn("private data", str(result))

    def test_no_specific_question_for_a_split_within_a_group(self):
        self.answers["spec_sufficient"].update(noul=.45, confidence=.55)
        for label, group in (("missing_product_requirement", "product_decision"),
                             ("repository_lookup", "implementation_context")):
            self.answers["spec_gap"] = choice(label, .79)
            result = self.route()
            self.assertEqual(result["diagnostic"]["category"], group)
            self.assertNotIn("suggested_question", result["diagnostic"])
            self.assertEqual(result["status"], "needs_review")

    def test_rounded_distribution_cannot_inflate_group_threshold(self):
        self.answers["spec_sufficient"].update(noul=.45, confidence=.55)
        gap = choice("repository_lookup", .55)
        gap["probabilities"].update(sufficient=.15, implementation_discretion=.105,
                                    missing_product_requirement=.10, conflicting_requirements=.04,
                                    unverifiable_acceptance=.04, unclear=.03)
        self.answers["spec_gap"] = gap
        result = self.route()
        self.assertLess(result["spec_gap"]["context_mass"], .80)
        self.assertEqual(result["diagnostic"]["category"], "unclear")

    def test_recommend_requires_full_live_flag(self):
        with patch.object(cli, "read_api_key", side_effect=AssertionError), redirect_stderr(io.StringIO()), \
             self.assertRaises(SystemExit) as error:
            cli.main(["recommend", "--task", "task", "--catalog", "catalog", "--liv"])
        self.assertEqual(error.exception.code, 2)

    def test_specific_conflict_question_takes_priority_over_generic_handoff_probe(self):
        self.answers.update(spec_sufficient={"type": "noul", "noul": .05, "confidence": .95},
                            missing_handoff_contents={"type": "noul", "noul": .93, "confidence": .93},
                            spec_gap=choice("conflicting_requirements"))
        result = self.route()
        self.assertEqual(result["status"], "needs_clarification")
        self.assertEqual(result["diagnostic"]["action"], "resolve_conflict")
        self.assertIn("precedence", result["clarification_question"])
        self.answers["spec_gap"] = choice("conflicting_requirements", .60)
        self.assertIn("handoff", self.route()["clarification_question"])

    def test_calibration_follows_specific_advice_before_group_mass(self):
        cases = json.loads((EXAMPLES / "calibration-v4.json").read_text())
        case = next(row for row in cases["cases"] if row["id"] == "unspecified_policy")
        cases["cases"] = [case]
        self.answers["spec_sufficient"].update(confidence=.65)
        missing = "missing_product_requirement"
        for label, other, expected, action in (
                (missing, "sufficient", "product", "clarify_product_behavior"),
                ("repository_lookup", missing, "context", "inspect_existing_contract"),
                ("unclear", missing, "unclear", "review_specification")):
            with self.subTest(label=label):
                signal = choice(label, .805)
                signal["probabilities"] = dict.fromkeys(SPEC_GAP["criteria"], 0.)
                signal["probabilities"].update({label: .805, other: .21})
                self.answers["spec_gap"] = signal
                report = calibration.run(cases, self.catalog, fixtures={case["id"]: self.response})
                row, = report["rows"]
                self.assertEqual(row["action"], action)
                self.assertEqual(row["suggested_review"], expected)
                group = report["metrics"][case["group"]]
                self.assertEqual(group["suggested_review_count"], int(expected != "unclear"))
                self.assertEqual(group["suggested_review_accuracy"],
                                 {"product": 1., "context": 0., "unclear": None}[expected])
        signal = choice(missing, .55)
        signal["probabilities"] = dict.fromkeys(SPEC_GAP["criteria"], 0.)
        signal["probabilities"].update({missing: .55, "conflicting_requirements": .30, "unclear": .15})
        self.answers["spec_gap"] = signal
        row, = calibration.run(cases, self.catalog, fixtures={case["id"]: self.response})["rows"]
        self.assertEqual((row["action"], row["suggested_review"]), ("review_product_decision", "product"))
        self.assertFalse(row["has_question"])

    def test_calibration_labels_never_enter_request_and_hold_is_not_accuracy(self):
        cases = json.loads((EXAMPLES / "calibration-v4.json").read_text())
        with patch.object(calibration, "read_api_key", side_effect=AssertionError):
            self.assertEqual(calibration.run(cases, self.catalog)["call_count"], 0)
            self.answers["spec_sufficient"].update(noul=.5, confidence=.5)
            fixtures = {}
            for case in cases["cases"]:
                self.answers["spec_gap"] = choice(case["expected_gap"])
                fixtures[case["id"]] = copy.deepcopy(self.response)
            report = calibration.run(cases, self.catalog, fixtures=fixtures)
            self.assertTrue(report["simulation"])
            self.assertEqual(report["metrics"]["work_summary"]["accuracy"], 1.)
            self.assertEqual(report["metrics"]["work_summary"]["holds"], 8)
            self.assertEqual(report["metrics"]["control"]["specific_suggestions"], 3)
            with self.assertRaises(ValueError):
                calibration.run(cases, self.catalog, live=True, fixtures=fixtures)
            duplicate = copy.deepcopy(cases)
            duplicate["cases"].append(cases["cases"][0])
            with self.assertRaises(ValueError):
                calibration.run(duplicate, self.catalog, live=True)
        with patch.object(calibration, "read_api_key", return_value="fake"), \
             patch.object(decision, "evaluate", side_effect=ValueError("hidden")) as send:
            incomplete = calibration.run(cases, self.catalog, live=True)
            self.assertEqual(incomplete["status"], "incomplete")
            self.assertNotIn("metrics", incomplete)
            self.assertEqual(incomplete["call_count"], 1)
            self.assertNotIn("expected_gap", str(send.call_args))
            self.assertNotIn("hidden", str(incomplete))

    def test_one_request_fixture_isolation_and_v3_cache_resume(self):
        self.answers["spec_gap"] = choice("repository_lookup")
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "assignments"
            with patch.object(cli, "evaluate", return_value=self.response) as evaluate, \
                 patch.object(cli, "read_api_key", return_value="fake"):
                created = cli.recommend(self.task, self.catalog, None, db, live=True)
                evaluate.assert_called_once()
            self.assertEqual(created["spec_gap"]["choice"], "repository_lookup")
            legacy = {**created, "policy_version": "3"}
            del legacy["spec_gap"]
            # A real v3 row predates both the adapter and its bound checksum.
            legacy.pop("decision_engine", None)
            legacy.pop("review_checksum", None)
            con = sqlite3.connect(db)
            try:
                con.execute("UPDATE assignments SET result=?", (json.dumps(legacy),))
                con.commit()
                with patch.object(cli, "read_api_key", side_effect=AssertionError), \
                     patch.object(cli, "evaluate", side_effect=AssertionError):
                    resumed = cli.recommend(self.task, self.catalog, None, db, live=True)
                self.assertEqual(resumed, {**legacy, "reused": True})
                self.assertEqual(json.loads(con.execute("SELECT result FROM assignments").fetchone()[0]), legacy)
            finally:
                con.close()
            self.answers["spec_sufficient"].update(noul=.55, confidence=.55)
            held = cli.recommend(dict(self.task, task_id="simulated"), self.catalog, self.response, db)
            self.assertTrue(held["simulation"])
            self.assertEqual(held["decision_source"], "fixture")


class AdvisoryTests(unittest.TestCase):
    def test_advisory_choice_sum_legacy_float_behavior(self):
        from model_selector.choices import parse_choice

        for other in (.06999, .07, .075, .07999, .08, .085, .095, .10, .10001, .105, .11, .11001):
            with self.subTest(other=other):
                probs = {"yes": .91, "no": other}
                answer = {"type": "choice", "choice": "yes", "confidence": .91,
                          "probabilities": probs}
                if other in (.06999, .07, .11, .11001):
                    with self.assertRaises(ValueError):
                        parse_choice(answer, probs)
                else:
                    self.assertEqual(parse_choice(answer, probs)["choice"], "yes")

    def setUp(self):
        self.packet = {"request": {"input": "test", "questions": {"plan_0": SPEC_GAP}},
                       "fixture": {"answers": {"plan_0": choice("sufficient")}}}

    def test_legacy_fixture_client_receives_compatible_simulation(self):
        with patch("sys.stdin") as stdin, patch("sys.stdout", new_callable=io.StringIO) as out, \
                patch.object(advisory, "send_request", side_effect=AssertionError):
            stdin.buffer.read.return_value = json.dumps(self.packet).encode()
            self.assertEqual(advisory.main(["--fixture"]), 0)
            result = json.loads(out.getvalue())
            self.assertEqual(result["model"], "gemini-decision-1")
            self.assertTrue(result["simulation"])

    def test_mismatched_model_does_not_send(self):
        with patch.object(advisory, "send_request") as send:
            self.assertEqual(advisory.main(["--live"]), 2)
            self.assertEqual(advisory.main(["--live", "--expected-model", "obsolete"]), 2)
            send.assert_not_called()

    def test_strict_separation_and_output_filtering(self):
        with patch.object(advisory, "read_api_key", side_effect=AssertionError):
            self.assertTrue(advisory.evaluate(self.packet)["simulation"])
            with self.assertRaises(ValueError):
                advisory.evaluate(self.packet, live=True)
        with patch.object(advisory, "read_api_key", return_value="fake"), \
             patch.object(advisory, "send_request", return_value={
                 **self.packet["fixture"], "raw": "secret",
                 "usage": {"total_tokens": 9, "total_input_tokens": True, "credential": "secret"},
             }) as send:
            result = advisory.evaluate({"request": self.packet["request"]}, live=True)
            self.assertEqual(result["decision_usage"], {"total_tokens": 9})
            self.assertNotIn("secret", str(result))
            self.assertFalse(result["simulation"])
            self.assertFalse(result["execution_authorized"])
            self.assertEqual(send.call_args.args[0], {"model": "gemini-decision-2", **self.packet["request"]})

    def test_invalid_response_not_accepted(self):
        for patch_data in ({"choice": "fake"}, {"choice": "unclear"}, {"confidence": True},
                           {"probabilities": {"sufficient": 1}}, {"type": "noul"}):
            packet = copy.deepcopy(self.packet)
            packet["fixture"]["answers"]["plan_0"].update(patch_data)
            with self.assertRaises(ValueError):
                advisory.evaluate(packet)
        for key in ("model", "endpoint", "media"):
            with patch.dict(self.packet["request"], {key: "invalid"}), self.assertRaises(ValueError):
                advisory.evaluate(self.packet)
