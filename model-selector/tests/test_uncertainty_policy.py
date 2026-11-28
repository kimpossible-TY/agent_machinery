from contextlib import redirect_stdout
import copy
import io
import json
import math
from pathlib import Path
import tempfile
import unittest

from model_selector import cli, core
from model_selector.core import (
    BINARY_MIN_CONFIDENCE,
    HIGH_TAIL_THRESHOLD,
    InvalidInput,
    MissingScoreDistribution,
    POLICY_VERSION,
    SCORE_ADJACENT_MIN_CONFIDENCE,
    SCORE_ADJACENT_MIN_MASS,
    SCORE_INTERIOR_MAX_OPPOSITE_MASS,
    SCORE_INTERIOR_MIN_PEAK,
    SCORE_INTERIOR_NEIGHBORHOOD_MIN_MASS,
    SCORE_MIN_CONFIDENCE,
    SCORE_SINGLE_MIN_MASS,
    SCORE_SUM_TOLERANCE,
    SPEC_SUFFICIENT_MIN_NOUL,
    VISUAL_OFF_MAX,
    VISUAL_ON_MIN,
    classify,
    route,
    score_metrics,
    score_min_confidence,
)

ALLOWED_STATUSES = {
    "assigned",
    "needs_review",
    "needs_clarification",
    "needs_decision",
    "unavailable",
    "error",
}

C1_ANSWERS = {
    "spec_sufficient": {
        "type": "noul",
        "confidence": 0.7854270399055474,
        "noul": 0.7854270399055474,
    },
    "complexity": {
        "type": "score",
        "confidence": 0.4069500312449147,
        "score": 1.228737614621019,
        "probabilities": {
            "2": 0.30696589570588295,
            "3": 0.06928526398811276,
            "1": 0.4069500312449147,
            "0": 0.21679880906108948,
        },
    },
    "impact": {
        "type": "score",
        "confidence": 0.4334862269299676,
        "score": 1.354856764292337,
        "probabilities": {
            "3": 0.13232315308769543,
            "0": 0.17199008093269552,
            "1": 0.4334862269299676,
            "2": 0.2622005390496416,
        },
    },
    "needs_visual": {
        "type": "noul",
        "confidence": 0.99,
        "noul": 0.01,
    },
}

C2_SYNTHETIC_A_ANSWERS = {
    "spec_sufficient": {
        "type": "noul",
        "confidence": 0.8641672565585721,
        "noul": 0.13583274344142796,
    },
    "complexity": {
        "type": "score",
        "confidence": 0.43797597457561255,
        "score": 1.2297529417773474,
        "probabilities": {
            "0": 0.20979834954552565,
            "3": 0.08732561544401131,
            "1": 0.43797597457561255,
            "2": 0.2649000604348505,
        },
    },
    "impact": {
        "type": "score",
        "confidence": 0.44464160053949026,
        "score": 1.4693932834200991,
        "probabilities": {
            "0": 0.09955567071178215,
            "3": 0.11314622538315369,
            "1": 0.44464160053949026,
            "2": 0.34265650336557385,
        },
    },
    "needs_visual": {
        "type": "noul",
        "confidence": 0.9761061076190216,
        "noul": 0.023893892380978384,
    },
}

C2_SYNTHETIC_B_ANSWERS = {
    **copy.deepcopy(C2_SYNTHETIC_A_ANSWERS),
    "spec_sufficient": {
        "type": "noul",
        "confidence": 0.9003105417194116,
        "noul": 0.09968945828058842,
    },
}

C3_ANSWERS = {
    "spec_sufficient": {
        "noul": 0.8015661265692481,
        "confidence": 0.8015661265692481,
        "type": "noul",
    },
    "complexity": {
        "score": 1.8410941407332062,
        "confidence": 0.5571036824925625,
        "type": "score",
        "probabilities": {
            "0": 0.027454078776152403,
            "1": 0.25971997022288706,
            "2": 0.5571036824925625,
            "3": 0.15572226850839804,
        },
    },
    "impact": {
        "score": 1.31492618987566,
        "confidence": 0.5563751262086074,
        "type": "score",
        "probabilities": {
            "0": 0.09462161700626784,
            "1": 0.5563751262086074,
            "2": 0.2884587066883214,
            "3": 0.06054455009680325,
        },
    },
    "needs_visual": {
        "noul": 0.26027378730061224,
        "confidence": 0.7397262126993878,
        "type": "noul",
    },
}


def make_fixture_task():
    return {
        "task_id": "policy-v2-fixture-f",
        "goal": "Implement deterministic uncertainty routing policy tests",
        "acceptance": ["All C1-C15 cases match POLICY_V2.md"],
        "required_tools": ["repository", "shell"],
        "environment": "local",
        "preference": "balanced",
        "blocked_quota_groups": [],
    }


def make_fixture_catalog(*, include_gui=False):
    profiles = [
        {
            "id": f"t{tier}",
            "executor": "codex",
            "model": f"model-t{tier}",
            "effort": "medium",
            "environment": "local",
            "quota_group": "primary",
            "tools": ["repository", "shell"],
            "availability": "available",
            "capability_tier": tier,
            "usage_rank": 0,
            "latency_rank": 0,
            "priority": 0,
        }
        for tier in (1, 2, 3)
    ]
    if include_gui:
        profiles.append(
            {
                "id": "g3",
                "executor": "codex",
                "model": "model-g3",
                "effort": "high",
                "environment": "local",
                "quota_group": "primary",
                "tools": ["repository", "shell", "gui"],
                "availability": "available",
                "capability_tier": 3,
                "usage_rank": 0,
                "latency_rank": 0,
                "priority": 0,
            }
        )
    return {"version": "fixture-f-1", "profiles": profiles}


def make_fixture_response():
    return {
        "answers": {
            "spec_sufficient": {"type": "noul", "noul": 0.95, "confidence": 0.95},
            "needs_visual": {"type": "noul", "noul": 0.05, "confidence": 0.95},
            "complexity": {
                "type": "score",
                "score": 1,
                "probabilities": {"0": 0, "1": 1, "2": 0, "3": 0},
                "confidence": 1,
            },
            "impact": {
                "type": "score",
                "score": 1,
                "probabilities": {"0": 0, "1": 1, "2": 0, "3": 0},
                "confidence": 1,
            },
        }
    }


def make_score_answer(p, *, score=None, confidence=None):
    expected = sum(i * p[i] for i in range(4))
    return {
        "type": "score",
        "score": expected if score is None else score,
        "probabilities": {str(i): p[i] for i in range(4)},
        "confidence": max(p) if confidence is None else confidence,
    }


def with_both_scores(p, *, score=None, confidence=None):
    response = make_fixture_response()
    ans = make_score_answer(p, score=score, confidence=confidence)
    response["answers"]["complexity"] = copy.deepcopy(ans)
    response["answers"]["impact"] = copy.deepcopy(ans)
    return response


class UncertaintyPolicyV2Tests(unittest.TestCase):
    def setUp(self):
        self.task = make_fixture_task()
        self.catalog = make_fixture_catalog()
        self.tier_by_id = {p["id"]: p["capability_tier"] for p in self.catalog["profiles"]}

    def assert_unassigned(self, result, expected_status, expected_reason):
        self.assertEqual(result["policy_version"], "3")
        self.assertEqual(result["status"], expected_status)
        self.assertEqual(result["reason_codes"], [expected_reason])
        self.assertNotIn("selection", result)
        self.assertNotIn("fallbacks", result)
        self.assertNotIn("execution_authorized", result)

    def assert_assigned(
        self,
        result,
        expected_id,
        expected_tier,
        *,
        expected_reason="eligible_profile_meets_rubric",
        response=None,
    ):
        self.assertEqual(result["policy_version"], "3")
        self.assertEqual(result["status"], "assigned")
        self.assertEqual(result["reason_codes"], [expected_reason])
        self.assertIs(result["execution_authorized"], False)
        self.assertEqual(result["selection"]["id"], expected_id)
        selected_tier = self.tier_by_id[result["selection"]["id"]]
        self.assertEqual(selected_tier, expected_tier)
        for fb in result["fallbacks"]:
            self.assertGreaterEqual(self.tier_by_id[fb["id"]], expected_tier)
        if response is not None:
            _, complexity, impact, _ = classify(response)
            cm = score_metrics(complexity)
            im = score_metrics(impact)
            raw_floor = max(1, math.ceil(max(complexity["score"], impact["score"])))
            eff_floor = max(1, math.ceil(max(cm["effective_score"], im["effective_score"])))
            self.assertGreaterEqual(selected_tier, raw_floor)
            self.assertGreaterEqual(selected_tier, eff_floor)
            high_tail = max(complexity["probabilities"]["3"], impact["probabilities"]["3"])
            if high_tail >= HIGH_TAIL_THRESHOLD:
                self.assertGreaterEqual(selected_tier, 3)

    def test_named_constants_match_policy_v2(self):
        self.assertEqual(POLICY_VERSION, "3")
        self.assertEqual(SPEC_SUFFICIENT_MIN_NOUL, 0.80)
        self.assertEqual(BINARY_MIN_CONFIDENCE, 0.70)
        self.assertEqual(SCORE_MIN_CONFIDENCE, 0.50)
        self.assertEqual(SCORE_ADJACENT_MIN_CONFIDENCE, 0.40)
        self.assertEqual(SCORE_SINGLE_MIN_MASS, 0.70)
        self.assertEqual(SCORE_ADJACENT_MIN_MASS, 0.80)
        self.assertEqual(SCORE_INTERIOR_MIN_PEAK, 0.50)
        self.assertEqual(SCORE_INTERIOR_NEIGHBORHOOD_MIN_MASS, 0.90)
        self.assertEqual(SCORE_INTERIOR_MAX_OPPOSITE_MASS, 0.05)
        self.assertEqual(SCORE_SUM_TOLERANCE, 0.02)
        self.assertEqual(HIGH_TAIL_THRESHOLD, 0.20)
        self.assertEqual(VISUAL_OFF_MAX, 0.30)
        self.assertEqual(VISUAL_ON_MIN, 0.80)
        self.assertTrue(issubclass(MissingScoreDistribution, InvalidInput))

    def test_c1_ctx1_recorded_variant_b_stops_on_spec_sufficiency(self):
        response = {"answers": copy.deepcopy(C1_ANSWERS)}
        result = route(self.task, self.catalog, response)
        self.assert_unassigned(result, "needs_review", "spec_sufficiency_uncertain")

    def test_c2_synthetic_recorded_variants_a_and_b_stop_on_spec_sufficiency(self):
        for variant, answers in (("A", C2_SYNTHETIC_A_ANSWERS), ("B", C2_SYNTHETIC_B_ANSWERS)):
            with self.subTest(variant=variant):
                result = route(self.task, self.catalog, {"answers": copy.deepcopy(answers)})
                self.assert_unassigned(result, "needs_review", "spec_sufficiency_uncertain")

    def test_c3_na24_recorded_adjacent_distribution_assigns_tier_2(self):
        response = {"answers": copy.deepcopy(C3_ANSWERS)}
        result = route(self.task, self.catalog, response)
        self.assert_assigned(result, "t2", 2, response=response)

        # Also verify the 3-decimal rounded summary from plan.json produces the same tier-2 assignment.
        rounded = copy.deepcopy(response)
        rounded["answers"]["complexity"].update(
            score=1.842,
            confidence=0.557,
            probabilities={"0": 0.027, "1": 0.260, "2": 0.557, "3": 0.156},
        )
        rounded["answers"]["impact"].update(
            score=1.315,
            confidence=0.556,
            probabilities={"0": 0.095, "1": 0.556, "2": 0.288, "3": 0.061},
        )
        rounded_result = route(self.task, self.catalog, rounded)
        self.assert_assigned(rounded_result, "t2", 2, response=rounded)

    def test_c4_c1_distribution_with_spec_fixed_095_stops_on_score_distribution_uncertain(self):
        response = {"answers": copy.deepcopy(C1_ANSWERS)}
        response["answers"]["spec_sufficient"] = {"type": "noul", "noul": 0.95, "confidence": 0.95}
        result = route(self.task, self.catalog, response)
        self.assert_unassigned(result, "needs_review", "score_distribution_uncertain")

        # Also verify the 3-decimal rounded variant from plan.json.
        rounded = copy.deepcopy(response)
        rounded["answers"]["complexity"].update(
            score=1.228,
            confidence=0.407,
            probabilities={"0": 0.217, "1": 0.407, "2": 0.307, "3": 0.069},
        )
        rounded["answers"]["impact"].update(
            score=1.353,
            confidence=0.433,
            probabilities={"0": 0.172, "1": 0.433, "2": 0.262, "3": 0.132},
        )
        rounded_result = route(self.task, self.catalog, rounded)
        self.assert_unassigned(rounded_result, "needs_review", "score_distribution_uncertain")

    def test_c5_uniform_distribution_never_assigned_even_with_high_tail(self):
        response = with_both_scores((0.25, 0.25, 0.25, 0.25), score=1.5, confidence=0.25)
        cm = score_metrics(response["answers"]["complexity"])
        self.assertAlmostEqual(cm["expected"], 1.5)
        self.assertAlmostEqual(cm["max_adj_pair_mass"], 0.50)
        self.assertAlmostEqual(cm["std"], math.sqrt(1.25))
        self.assertFalse(cm["concentrated"])
        result = route(self.task, self.catalog, response)
        self.assert_unassigned(result, "needs_review", "score_distribution_uncertain")

        # Even if reported confidence is artificially high (0.90), uniform distribution still fails concentration.
        high_conf = with_both_scores((0.25, 0.25, 0.25, 0.25), score=1.5, confidence=0.90)
        self.assert_unassigned(
            route(self.task, self.catalog, high_conf),
            "needs_review",
            "score_distribution_uncertain",
        )

    def test_c6_bimodal_distributions_never_assigned(self):
        for label, p, expected_std in (
            ("a", (0.5, 0.0, 0.0, 0.5), 1.5),
            ("b", (0.45, 0.05, 0.05, 0.45), math.sqrt(2.05)),
        ):
            with self.subTest(variant=label):
                response = with_both_scores(p)
                cm = score_metrics(response["answers"]["complexity"])
                self.assertAlmostEqual(cm["expected"], 1.5)
                self.assertAlmostEqual(cm["max_adj_pair_mass"], 0.50)
                self.assertAlmostEqual(cm["std"], expected_std)
                self.assertFalse(cm["concentrated"])
                result = route(self.task, self.catalog, response)
                self.assert_unassigned(result, "needs_review", "score_distribution_uncertain")

    def test_c7_non_adjacent_split_never_assigned(self):
        response = with_both_scores((0.5, 0.0, 0.5, 0.0))
        cm = score_metrics(response["answers"]["complexity"])
        self.assertAlmostEqual(cm["expected"], 1.0)
        self.assertAlmostEqual(cm["max_adj_pair_mass"], 0.50)
        self.assertAlmostEqual(cm["std"], 1.0)
        self.assertFalse(cm["concentrated"])
        result = route(self.task, self.catalog, response)
        self.assert_unassigned(result, "needs_review", "score_distribution_uncertain")

    def test_c8_adjacent_mid_split_assigns_tier_2(self):
        response = with_both_scores((0.0, 0.5, 0.5, 0.0))
        cm = score_metrics(response["answers"]["complexity"])
        self.assertAlmostEqual(cm["expected"], 1.5)
        self.assertAlmostEqual(cm["max_adj_pair_mass"], 1.0)
        self.assertAlmostEqual(cm["std"], 0.5)
        self.assertTrue(cm["concentrated"])
        result = route(self.task, self.catalog, response)
        self.assert_assigned(result, "t2", 2, response=response)

    def test_c9_adjacent_top_split_assigns_tier_3(self):
        response = with_both_scores((0.0, 0.0, 0.5, 0.5))
        cm = score_metrics(response["answers"]["complexity"])
        self.assertAlmostEqual(cm["expected"], 2.5)
        self.assertAlmostEqual(cm["max_adj_pair_mass"], 1.0)
        self.assertAlmostEqual(cm["std"], 0.5)
        self.assertTrue(cm["concentrated"])
        result = route(self.task, self.catalog, response)
        self.assert_assigned(result, "t3", 3, response=response)

    def test_c10_concentrated_distribution_assigns_tier_2(self):
        response = with_both_scores((0.0, 0.9, 0.1, 0.0))
        cm = score_metrics(response["answers"]["complexity"])
        self.assertAlmostEqual(cm["expected"], 1.1)
        self.assertAlmostEqual(cm["max_adj_pair_mass"], 1.0)
        self.assertAlmostEqual(cm["std"], 0.3)
        self.assertTrue(cm["concentrated"])
        result = route(self.task, self.catalog, response)
        self.assert_assigned(result, "t2", 2, response=response)

    def test_c11_needs_visual_mid_range_and_low_confidence_never_assign_non_gui(self):
        # C11a: noul=0.5, confidence=0.5 -> stopped at binary confidence gate
        r50 = make_fixture_response()
        r50["answers"]["needs_visual"] = {"type": "noul", "noul": 0.50, "confidence": 0.50}
        res50 = route(self.task, self.catalog, r50)
        self.assert_unassigned(res50, "needs_review", "low_confidence_binary")

        # C11b: noul=0.75, confidence=0.75 -> stopped at visual_uncertain gate even if GUI exists
        r75 = make_fixture_response()
        r75["answers"]["needs_visual"] = {"type": "noul", "noul": 0.75, "confidence": 0.75}
        for cat in (self.catalog, make_fixture_catalog(include_gui=True)):
            res75 = route(self.task, cat, r75)
            self.assert_unassigned(res75, "needs_review", "visual_uncertain")

    def test_c12_spec_sufficient_low_confidence_stops_with_low_confidence_binary(self):
        response = make_fixture_response()
        response["answers"]["spec_sufficient"] = {"type": "noul", "noul": 0.90, "confidence": 0.50}
        result = route(self.task, self.catalog, response)
        self.assert_unassigned(result, "needs_review", "low_confidence_binary")

    def test_c13_high_tail_with_concentrated_mass_escalates_to_tier_3(self):
        for label, p, expected_e, expected_adj, expected_std in (
            ("a", (0.8, 0.0, 0.0, 0.2), 0.6, 0.8, 1.2),
            ("b", (0.0, 0.8, 0.0, 0.2), 1.4, 0.8, 0.8),
            ("c", (0.0, 0.0, 0.8, 0.2), 2.2, 1.0, 0.4),
        ):
            with self.subTest(variant=label):
                response = with_both_scores(p)
                cm = score_metrics(response["answers"]["complexity"])
                self.assertAlmostEqual(cm["expected"], expected_e)
                self.assertAlmostEqual(cm["max_adj_pair_mass"], expected_adj)
                self.assertAlmostEqual(cm["std"], expected_std)
                self.assertTrue(cm["concentrated"])
                result = route(self.task, self.catalog, response)
                self.assert_assigned(result, "t3", 3, response=response)

    def test_c14_bypass_and_preflight_paths_match_v1_contract(self):
        # C14a: requested_profile=t1, acceptance=[], response=None
        t_a = {**self.task, "requested_profile": "t1", "acceptance": []}
        res_a = route(t_a, self.catalog, None)
        self.assert_assigned(
            res_a,
            "t1",
            1,
            expected_reason="user_selected_profile",
        )

        # C14b: requested_profile=missing, acceptance=[]
        t_b = {**self.task, "requested_profile": "missing", "acceptance": []}
        res_b = route(t_b, self.catalog, None)
        self.assert_unassigned(res_b, "unavailable", "requested_profile_not_eligible")

        # C14c: no requested_profile, acceptance=[]
        t_c = {**self.task, "acceptance": []}
        res_c = route(t_c, self.catalog, make_fixture_response())
        self.assert_unassigned(res_c, "needs_clarification", "missing_acceptance_criteria")

        # C14d: all candidates availability=unknown, valid acceptance
        cat_d = copy.deepcopy(self.catalog)
        for p in cat_d["profiles"]:
            p["availability"] = "unknown"
        res_d = route(self.task, cat_d, make_fixture_response())
        self.assert_unassigned(res_d, "unavailable", "no_available_eligible_profile")

        # C14e: valid candidates, response=None
        res_e = route(self.task, self.catalog, None)
        self.assert_unassigned(res_e, "needs_decision", "decision_required")

        # C14f: requested_profile=t1, required_tools=[gui], t1 lacks gui
        t_f = {**self.task, "requested_profile": "t1", "required_tools": ["gui"]}
        res_f = route(t_f, self.catalog, make_fixture_response())
        self.assert_unassigned(res_f, "unavailable", "requested_profile_not_eligible")

    def test_c15_all_results_obey_status_allowlist_and_authorization_invariants(self):
        c4_answers = copy.deepcopy(C1_ANSWERS)
        c4_answers["spec_sufficient"] = {"type": "noul", "noul": 0.95, "confidence": 0.95}
        c11a = make_fixture_response()
        c11a["answers"]["needs_visual"] = {"type": "noul", "noul": 0.50, "confidence": 0.50}
        c11b = make_fixture_response()
        c11b["answers"]["needs_visual"] = {"type": "noul", "noul": 0.75, "confidence": 0.75}
        c12 = make_fixture_response()
        c12["answers"]["spec_sufficient"] = {"type": "noul", "noul": 0.90, "confidence": 0.50}
        unknown_cat = copy.deepcopy(self.catalog)
        for p in unknown_cat["profiles"]:
            p["availability"] = "unknown"

        results = [
            route(self.task, self.catalog, {"answers": copy.deepcopy(C1_ANSWERS)}),
            route(self.task, self.catalog, {"answers": copy.deepcopy(C2_SYNTHETIC_A_ANSWERS)}),
            route(self.task, self.catalog, {"answers": copy.deepcopy(C2_SYNTHETIC_B_ANSWERS)}),
            route(self.task, self.catalog, {"answers": copy.deepcopy(C3_ANSWERS)}),
            route(self.task, self.catalog, {"answers": c4_answers}),
            route(self.task, self.catalog, with_both_scores((0.25, 0.25, 0.25, 0.25))),
            route(self.task, self.catalog, with_both_scores((0.5, 0.0, 0.0, 0.5))),
            route(self.task, self.catalog, with_both_scores((0.45, 0.05, 0.05, 0.45))),
            route(self.task, self.catalog, with_both_scores((0.5, 0.0, 0.5, 0.0))),
            route(self.task, self.catalog, with_both_scores((0.0, 0.5, 0.5, 0.0))),
            route(self.task, self.catalog, with_both_scores((0.0, 0.0, 0.5, 0.5))),
            route(self.task, self.catalog, with_both_scores((0.0, 0.9, 0.1, 0.0))),
            route(self.task, self.catalog, c11a),
            route(self.task, self.catalog, c11b),
            route(self.task, self.catalog, c12),
            route(self.task, self.catalog, with_both_scores((0.8, 0.0, 0.0, 0.2))),
            route(self.task, self.catalog, with_both_scores((0.0, 0.8, 0.0, 0.2))),
            route(self.task, self.catalog, with_both_scores((0.0, 0.0, 0.8, 0.2))),
            route({**self.task, "requested_profile": "t1", "acceptance": []}, self.catalog, None),
            route({**self.task, "requested_profile": "missing", "acceptance": []}, self.catalog, None),
            route({**self.task, "acceptance": []}, self.catalog, make_fixture_response()),
            route(self.task, unknown_cat, make_fixture_response()),
            route(self.task, self.catalog, None),
            route({**self.task, "requested_profile": "t1", "required_tools": ["gui"]}, self.catalog, None),
        ]

        # Malformed subcase: direct route raises InvalidInput; CLI produces error / invalid_input_state_or_provider_failure
        malformed = make_fixture_response()
        malformed["answers"]["impact"]["probabilities"]["1"] = float("nan")
        with self.assertRaises(InvalidInput):
            route(self.task, self.catalog, malformed)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task_path = root / "task.json"
            cat_path = root / "catalog.json"
            dec_path = root / "decision.json"
            task_path.write_text(json.dumps(self.task))
            cat_path.write_text(json.dumps(self.catalog))
            dec_path.write_text(json.dumps(malformed))
            buf = io.StringIO()
            with unittest.mock.patch(
                "sys.argv",
                [
                    "model-selector",
                    "recommend",
                    "--task",
                    str(task_path),
                    "--catalog",
                    str(cat_path),
                    "--decision-file",
                    str(dec_path),
                    "--state",
                    str(root / "state.sqlite3"),
                ],
            ), redirect_stdout(buf):
                exit_code = cli.main()
            self.assertEqual(exit_code, 1)
            cli_error = json.loads(buf.getvalue())
            self.assertEqual(cli_error["status"], "error")
            self.assertEqual(cli_error["reason_codes"], ["invalid_input_state_or_provider_failure"])
            results.append(cli_error)

        self.assertTrue(
            all(
                r["status"] in ALLOWED_STATUSES
                and (r["status"] != "assigned" or r.get("execution_authorized") is False)
                for r in results
            )
        )

    def test_boundaries_and_missing_vs_malformed_distributions(self):
        # spec_sufficient boundary 0.80
        spec_pass = make_fixture_response()
        spec_pass["answers"]["spec_sufficient"]["noul"] = 0.80
        self.assert_assigned(route(self.task, self.catalog, spec_pass), "t1", 1, response=spec_pass)

        spec_fail = make_fixture_response()
        spec_fail["answers"]["spec_sufficient"]["noul"] = 0.799999
        self.assert_unassigned(
            route(self.task, self.catalog, spec_fail),
            "needs_review",
            "spec_sufficiency_uncertain",
        )

        # binary confidence boundary 0.70
        for field in ("spec_sufficient", "needs_visual"):
            b_pass = make_fixture_response()
            b_pass["answers"][field]["confidence"] = 0.70
            self.assert_assigned(route(self.task, self.catalog, b_pass), "t1", 1, response=b_pass)

            b_fail = make_fixture_response()
            b_fail["answers"][field]["confidence"] = 0.699999
            self.assert_unassigned(
                route(self.task, self.catalog, b_fail),
                "needs_review",
                "low_confidence_binary",
            )

        # needs_visual boundaries 0.30 and 0.80
        v_off = make_fixture_response()
        v_off["answers"]["needs_visual"] = {"type": "noul", "noul": 0.30, "confidence": 0.70}
        self.assert_assigned(route(self.task, self.catalog, v_off), "t1", 1, response=v_off)

        for mid in (0.300001, 0.799999):
            v_mid = make_fixture_response()
            v_mid["answers"]["needs_visual"] = {"type": "noul", "noul": mid, "confidence": 0.70}
            self.assert_unassigned(
                route(self.task, make_fixture_catalog(include_gui=True), v_mid),
                "needs_review",
                "visual_uncertain",
            )

        v_on = make_fixture_response()
        v_on["answers"]["needs_visual"] = {"type": "noul", "noul": 0.80, "confidence": 0.80}
        self.assert_unassigned(
            route(self.task, self.catalog, v_on),
            "unavailable",
            "no_profile_meets_decision_requirements",
        )
        gui_cat = make_fixture_catalog(include_gui=True)
        gui_res = route(self.task, gui_cat, v_on)
        self.assertEqual(gui_res["status"], "assigned")
        self.assertEqual(gui_res["selection"]["id"], "g3")
        self.assertEqual(gui_res["fallbacks"], [])
        self.assertIs(gui_res["execution_authorized"], False)

        # 4-level concentration and confidence independence (split by concentration path)
        for bad_single_conf in (0.30, 0.399999):
            low_score_conf = with_both_scores((0.0, 0.9, 0.1, 0.0), score=1.1, confidence=bad_single_conf)
            self.assert_unassigned(
                route(self.task, self.catalog, low_score_conf),
                "needs_review",
                "uncertain_decision",
            )
        min_score_conf = with_both_scores((0.0, 0.9, 0.1, 0.0), score=1.1, confidence=0.50)
        self.assert_assigned(route(self.task, self.catalog, min_score_conf), "t2", 2, response=min_score_conf)

        # Adjacent-pair-only concentration (max_p < 0.70, max_adj_pair_mass >= 0.80) uses SCORE_ADJACENT_MIN_CONFIDENCE = 0.40
        adj_exact = with_both_scores((0.10, 0.40, 0.40, 0.10), score=1.5, confidence=0.40)
        self.assert_assigned(route(self.task, self.catalog, adj_exact), "t2", 2, response=adj_exact)

        adj_below = with_both_scores((0.10, 0.40, 0.40, 0.10), score=1.5, confidence=0.399999)
        self.assert_unassigned(
            route(self.task, self.catalog, adj_below),
            "needs_review",
            "uncertain_decision",
        )

        adj_realistic = with_both_scores((0.0373, 0.4740, 0.4249, 0.0638), score=1.5153, confidence=0.4740)
        self.assert_assigned(route(self.task, self.catalog, adj_realistic), "t2", 2, response=adj_realistic)

        # Independent per-question floor: adjacent-only complexity cannot relax single-dominant impact confidence
        mixed_paths = make_fixture_response()
        mixed_paths["answers"]["complexity"] = make_score_answer((0.05, 0.47, 0.43, 0.05), score=1.48, confidence=0.47)
        mixed_paths["answers"]["impact"] = make_score_answer((0.0, 0.9, 0.1, 0.0), score=1.1, confidence=0.39)
        self.assert_unassigned(
            route(self.task, self.catalog, mixed_paths),
            "needs_review",
            "uncertain_decision",
        )

        # Conservative uplift when reported score < expected vs when reported score > expected
        uplift = with_both_scores((0.0, 0.5, 0.5, 0.0), score=1.0, confidence=0.50)
        self.assert_assigned(route(self.task, self.catalog, uplift), "t2", 2, response=uplift)

        higher_reported = with_both_scores((0.0, 0.9, 0.1, 0.0), score=2.2, confidence=0.90)
        self.assert_assigned(
            route(self.task, self.catalog, higher_reported),
            "t3",
            3,
            response=higher_reported,
        )

        # Missing probabilities key -> MissingScoreDistribution in classify(), needs_review/score_distribution_missing in route()
        for key in ("complexity", "impact"):
            for conf in (0.90, 0.40):
                missing_dist = make_fixture_response()
                missing_dist["answers"][key]["confidence"] = conf
                del missing_dist["answers"][key]["probabilities"]
                with self.assertRaises(MissingScoreDistribution):
                    classify(missing_dist)
                self.assert_unassigned(
                    route(self.task, self.catalog, missing_dist),
                    "needs_review",
                    "score_distribution_missing",
                )

        # Malformed probabilities or other malformed field alongside missing probabilities -> InvalidInput (NOT caught by route)
        for bad_probs in (None, {}, ["0", "1", "2", "3"], {"0": 0.5, "1": 0.5, "2": 0.0}, {"0": 0.5, "1": 0.2, "2": 0.1, "3": 0.1}):
            bad = make_fixture_response()
            bad["answers"]["complexity"]["probabilities"] = bad_probs
            with self.assertRaises(InvalidInput) as ctx:
                route(self.task, self.catalog, bad)
            self.assertNotIsInstance(ctx.exception, MissingScoreDistribution)

        mixed_bad = make_fixture_response()
        del mixed_bad["answers"]["complexity"]["probabilities"]
        mixed_bad["answers"]["impact"]["score"] = 3.5
        with self.assertRaises(InvalidInput) as ctx:
            route(self.task, self.catalog, mixed_bad)
        self.assertNotIsInstance(ctx.exception, MissingScoreDistribution)

    def test_huge_integers_raise_invalid_input_and_cli_error(self):
        mutations = (
            ("spec_sufficient.noul", lambda r, v: r["answers"]["spec_sufficient"].__setitem__("noul", v)),
            ("needs_visual.noul", lambda r, v: r["answers"]["needs_visual"].__setitem__("noul", v)),
            ("spec_sufficient.confidence", lambda r, v: r["answers"]["spec_sufficient"].__setitem__("confidence", v)),
            ("complexity.confidence", lambda r, v: r["answers"]["complexity"].__setitem__("confidence", v)),
            ("complexity.score", lambda r, v: r["answers"]["complexity"].__setitem__("score", v)),
            ("impact.score", lambda r, v: r["answers"]["impact"].__setitem__("score", v)),
            ("complexity.probabilities.0", lambda r, v: r["answers"]["complexity"]["probabilities"].__setitem__("0", v)),
            ("impact.probabilities.0", lambda r, v: r["answers"]["impact"]["probabilities"].__setitem__("0", v)),
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task_path = root / "task.json"
            cat_path = root / "catalog.json"
            dec_path = root / "decision.json"
            task_path.write_text(json.dumps(self.task))
            cat_path.write_text(json.dumps(self.catalog))

            for huge in (10**400, -(10**400)):
                for label, mutate in mutations:
                    with self.subTest(field=label, value="10**400" if huge > 0 else "-10**400"):
                        bad = make_fixture_response()
                        mutate(bad, huge)
                        with self.assertRaises(InvalidInput) as classify_ctx:
                            classify(bad)
                        self.assertNotIsInstance(classify_ctx.exception, MissingScoreDistribution)
                        with self.assertRaises(InvalidInput) as route_ctx:
                            route(self.task, self.catalog, bad)
                        self.assertNotIsInstance(route_ctx.exception, MissingScoreDistribution)

                        dec_path.write_text(json.dumps(bad))
                        buf = io.StringIO()
                        with unittest.mock.patch(
                            "sys.argv",
                            [
                                "model-selector",
                                "recommend",
                                "--task",
                                str(task_path),
                                "--catalog",
                                str(cat_path),
                                "--decision-file",
                                str(dec_path),
                                "--state",
                                str(root / "state.sqlite3"),
                            ],
                        ), redirect_stdout(buf):
                            exit_code = cli.main()
                        self.assertEqual(exit_code, 1)
                        cli_error = json.loads(buf.getvalue())
                        self.assertEqual(cli_error["status"], "error")
                        self.assertEqual(cli_error["reason_codes"], ["invalid_input_state_or_provider_failure"])

    def test_non_dict_profile_and_missing_tools_raise_invalid_input_and_cli_error(self):
        with self.assertRaises(InvalidInput):
            core.validate([], self.catalog)
        with self.assertRaises(InvalidInput):
            core.validate(self.task, [])

        bad_catalogs = []
        for bad_entry in (None, 123, [], "x"):
            cat = copy.deepcopy(self.catalog)
            cat["profiles"] = [bad_entry]
            bad_catalogs.append((f"non_dict_{type(bad_entry).__name__}", cat))

        missing_tools_cat = copy.deepcopy(self.catalog)
        del missing_tools_cat["profiles"][0]["tools"]
        bad_catalogs.append(("missing_tools", missing_tools_cat))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            task_path = root / "task.json"
            cat_path = root / "catalog.json"
            dec_path = root / "decision.json"
            task_path.write_text(json.dumps(self.task))
            dec_path.write_text(json.dumps(make_fixture_response()))

            for label, bad_cat in bad_catalogs:
                with self.subTest(case=label):
                    with self.assertRaises(InvalidInput):
                        core.validate(self.task, bad_cat)
                    with self.assertRaises(InvalidInput):
                        route(self.task, bad_cat, make_fixture_response())

                    cat_path.write_text(json.dumps(bad_cat))
                    buf = io.StringIO()
                    with unittest.mock.patch(
                        "sys.argv",
                        [
                            "model-selector",
                            "recommend",
                            "--task",
                            str(task_path),
                            "--catalog",
                            str(cat_path),
                            "--decision-file",
                            str(dec_path),
                            "--state",
                            str(root / "state.sqlite3"),
                        ],
                    ), redirect_stdout(buf):
                        exit_code = cli.main()
                    self.assertEqual(exit_code, 1)
                    cli_error = json.loads(buf.getvalue())
                    self.assertEqual(cli_error["status"], "error")
                    self.assertEqual(cli_error["reason_codes"], ["invalid_input_state_or_provider_failure"])

    def test_recorded_na24_c9a_and_c9b_interior_unimodal_assign_tier_2(self):
        cases = (
            (
                "NA24-R01-C9A",
                (0.057547635573776505, 0.6268606414586697, 0.28869695153307523, 0.026894771434478753),
                1.2849388588282564,
                0.6268606414586697,
                (0.24482275775812992, 0.5520197186422539, 0.17047658259408818, 0.032680941005528076),
                0.9910157068470145,
                0.5520197186422539,
            ),
            (
                "NA24-R01-C9B",
                (0.0032528828422484298, 0.10413879520846099, 0.7873026471498612, 0.10530567479942926),
                1.9946611139064712,
                0.7873026471498612,
                (0.17165878959318379, 0.5920412739897647, 0.2066619177147432, 0.02963801870230828),
                1.0942791655261759,
                0.5920412739897647,
            ),
        )
        for label, c_p, c_score, c_conf, i_p, i_score, i_conf in cases:
            with self.subTest(case=label):
                response = make_fixture_response()
                response["answers"]["complexity"] = make_score_answer(
                    c_p, score=c_score, confidence=c_conf
                )
                response["answers"]["impact"] = make_score_answer(
                    i_p, score=i_score, confidence=i_conf
                )
                im = score_metrics(response["answers"]["impact"])
                self.assertIs(im["single_concentrated"], False)
                self.assertIs(im["adjacent_concentrated"], False)
                self.assertIs(im["interior_unimodal_concentrated"], True)
                self.assertIs(im["concentrated"], True)
                result = route(self.task, self.catalog, response)
                self.assert_assigned(
                    result,
                    "t2",
                    2,
                    expected_reason="eligible_profile_meets_rubric",
                    response=response,
                )

    def test_symmetric_k2_interior_unimodal_tier_and_high_tail_escalation(self):
        # p[3] < 0.20 -> Tier 2 via ceil(expected = 1.88) = 2
        r_t2 = with_both_scores((0.03, 0.24, 0.55, 0.18), confidence=0.55)
        m_t2 = score_metrics(r_t2["answers"]["complexity"])
        self.assertIs(m_t2["single_concentrated"], False)
        self.assertIs(m_t2["adjacent_concentrated"], False)
        self.assertIs(m_t2["interior_unimodal_concentrated"], True)
        self.assertIs(m_t2["concentrated"], True)
        self.assertAlmostEqual(m_t2["expected"], 1.88)
        self.assert_assigned(route(self.task, self.catalog, r_t2), "t2", 2, response=r_t2)

        # p[3] >= 0.20 -> Escalated to Tier 3 via HIGH_TAIL_THRESHOLD = 0.20
        r_t3 = with_both_scores((0.04, 0.25, 0.51, 0.20), confidence=0.51)
        m_t3 = score_metrics(r_t3["answers"]["complexity"])
        self.assertIs(m_t3["single_concentrated"], False)
        self.assertIs(m_t3["adjacent_concentrated"], False)
        self.assertIs(m_t3["interior_unimodal_concentrated"], True)
        self.assertIs(m_t3["concentrated"], True)
        self.assertAlmostEqual(m_t3["expected"], 1.87)
        self.assert_assigned(route(self.task, self.catalog, r_t3), "t3", 3, response=r_t3)

    def test_interior_unimodal_exact_threshold_boundaries(self):
        # Peak mass: 0.50 passes vs 0.499999 fails (both k=1 and k=2)
        for label, p_pass, expected_id, expected_tier, p_fail in (
            ("k1", (0.25, 0.50, 0.25, 0.00), "t1", 1, (0.250001, 0.499999, 0.25, 0.00)),
            ("k2", (0.00, 0.25, 0.50, 0.25), "t3", 3, (0.00, 0.25, 0.499999, 0.250001)),
        ):
            with self.subTest(boundary="peak", level=label):
                pass_resp = with_both_scores(p_pass, confidence=0.50)
                pm = score_metrics(pass_resp["answers"]["complexity"])
                self.assertIs(pm["single_concentrated"], False)
                self.assertIs(pm["adjacent_concentrated"], False)
                self.assertIs(pm["interior_unimodal_concentrated"], True)
                self.assert_assigned(
                    route(self.task, self.catalog, pass_resp),
                    expected_id,
                    expected_tier,
                    response=pass_resp,
                )

                fail_resp = with_both_scores(p_fail, confidence=0.50)
                fm = score_metrics(fail_resp["answers"]["complexity"])
                self.assertIs(fm["interior_unimodal_concentrated"], False)
                self.assertIs(fm["concentrated"], False)
                self.assert_unassigned(
                    route(self.task, self.catalog, fail_resp),
                    "needs_review",
                    "score_distribution_uncertain",
                )

        # Neighborhood mass: direct score_metrics() at 0.90 vs 0.899999 (k=1 and k=2)
        # plus route() within SCORE_SUM_TOLERANCE (0.98 sum with p[opp]=0.05 vs 0.050001)
        for label, p_exact, p_below, p_route_pass, expected_id, expected_tier, p_route_fail in (
            (
                "k1",
                (0.25, 0.50, 0.15, 0.05),
                (0.25, 0.50, 0.149999, 0.05),
                (0.24, 0.52, 0.175, 0.05),
                "t2",
                2,
                (0.24, 0.52, 0.174999, 0.050001),
            ),
            (
                "k2",
                (0.05, 0.15, 0.50, 0.25),
                (0.05, 0.149999, 0.50, 0.25),
                (0.05, 0.24, 0.52, 0.175),
                "t2",
                2,
                (0.050001, 0.24, 0.52, 0.174999),
            ),
        ):
            with self.subTest(boundary="neighborhood", level=label):
                m_exact = score_metrics(make_score_answer(p_exact))
                self.assertIs(m_exact["single_concentrated"], False)
                self.assertIs(m_exact["adjacent_concentrated"], False)
                self.assertIs(m_exact["interior_unimodal_concentrated"], True)
                self.assertIs(m_exact["concentrated"], True)

                m_below = score_metrics(make_score_answer(p_below))
                self.assertIs(m_below["single_concentrated"], False)
                self.assertIs(m_below["adjacent_concentrated"], False)
                self.assertIs(m_below["interior_unimodal_concentrated"], False)
                self.assertIs(m_below["concentrated"], False)

                route_pass = with_both_scores(p_route_pass, confidence=0.52)
                self.assert_assigned(
                    route(self.task, self.catalog, route_pass),
                    expected_id,
                    expected_tier,
                    response=route_pass,
                )
                route_fail = with_both_scores(p_route_fail, confidence=0.52)
                self.assert_unassigned(
                    route(self.task, self.catalog, route_fail),
                    "needs_review",
                    "score_distribution_uncertain",
                )

        # Opposite extreme mass: 0.05 passes vs 0.050001 fails (k=1 and k=2)
        for label, p_pass, expected_id, expected_tier, p_fail in (
            ("k1", (0.24, 0.52, 0.19, 0.05), "t2", 2, (0.239999, 0.52, 0.19, 0.050001)),
            ("k2", (0.05, 0.24, 0.52, 0.19), "t2", 2, (0.050001, 0.24, 0.52, 0.189999)),
        ):
            with self.subTest(boundary="opposite_mass", level=label):
                pass_resp = with_both_scores(p_pass, confidence=0.52)
                pm = score_metrics(pass_resp["answers"]["complexity"])
                self.assertIs(pm["single_concentrated"], False)
                self.assertIs(pm["adjacent_concentrated"], False)
                self.assertIs(pm["interior_unimodal_concentrated"], True)
                self.assert_assigned(
                    route(self.task, self.catalog, pass_resp),
                    expected_id,
                    expected_tier,
                    response=pass_resp,
                )

                fail_resp = with_both_scores(p_fail, confidence=0.52)
                fm = score_metrics(fail_resp["answers"]["complexity"])
                self.assertIs(fm["interior_unimodal_concentrated"], False)
                self.assertIs(fm["concentrated"], False)
                self.assert_unassigned(
                    route(self.task, self.catalog, fail_resp),
                    "needs_review",
                    "score_distribution_uncertain",
                )

    def test_per_path_confidence_floor_boundaries(self):
        # 1) interior_unimodal_concentrated-only path -> 0.50 passes, 0.49 fails
        for label, p in (
            ("k1_interior_only", (0.24, 0.52, 0.19, 0.05)),
            ("k2_interior_only", (0.05, 0.24, 0.52, 0.19)),
        ):
            with self.subTest(path=label):
                m = score_metrics(make_score_answer(p))
                self.assertIs(m["single_concentrated"], False)
                self.assertIs(m["adjacent_concentrated"], False)
                self.assertIs(m["interior_unimodal_concentrated"], True)
                self.assertEqual(score_min_confidence(m), SCORE_MIN_CONFIDENCE)

                ok = with_both_scores(p, confidence=0.50)
                self.assert_assigned(route(self.task, self.catalog, ok), "t2", 2, response=ok)

                low = with_both_scores(p, confidence=0.49)
                self.assert_unassigned(
                    route(self.task, self.catalog, low),
                    "needs_review",
                    "uncertain_decision",
                )

        # 2) adjacent_concentrated-only path (with and without interior_unimodal_concentrated) -> 0.40 vs 0.399999
        for label, p, expect_interior in (
            ("adjacent_and_interior", (0.15, 0.55, 0.27, 0.03), True),
            ("adjacent_no_interior", (0.10, 0.40, 0.40, 0.10), False),
        ):
            with self.subTest(path=label):
                m = score_metrics(make_score_answer(p))
                self.assertIs(m["single_concentrated"], False)
                self.assertIs(m["adjacent_concentrated"], True)
                self.assertIs(m["interior_unimodal_concentrated"], expect_interior)
                self.assertEqual(score_min_confidence(m), SCORE_ADJACENT_MIN_CONFIDENCE)

                ok = with_both_scores(p, confidence=0.40)
                self.assert_assigned(route(self.task, self.catalog, ok), "t2", 2, response=ok)

                low = with_both_scores(p, confidence=0.399999)
                self.assert_unassigned(
                    route(self.task, self.catalog, low),
                    "needs_review",
                    "uncertain_decision",
                )

        # 3) single_concentrated path -> 0.40 passes, below 0.40 fails
        for label, p in (
            ("single_dominant", (0.0, 0.9, 0.1, 0.0)),
            ("single_with_interior", (0.05, 0.70, 0.22, 0.03)),
        ):
            with self.subTest(path=label):
                m = score_metrics(make_score_answer(p))
                self.assertIs(m["single_concentrated"], True)
                self.assertEqual(score_min_confidence(m), SCORE_ADJACENT_MIN_CONFIDENCE)

                ok = with_both_scores(p, confidence=0.40)
                self.assert_assigned(route(self.task, self.catalog, ok), "t2", 2, response=ok)

                low = with_both_scores(p, confidence=0.399999)
                self.assert_unassigned(
                    route(self.task, self.catalog, low),
                    "needs_review",
                    "uncertain_decision",
                )

    def test_non_regression_blocked_distributions_remain_uncertain(self):
        # C4
        c4_response = {"answers": copy.deepcopy(C1_ANSWERS)}
        c4_response["answers"]["spec_sufficient"] = {"type": "noul", "noul": 0.95, "confidence": 0.95}
        self.assert_unassigned(
            route(self.task, self.catalog, c4_response),
            "needs_review",
            "score_distribution_uncertain",
        )

        blocked_cases = (
            ("C5_uniform", (0.25, 0.25, 0.25, 0.25)),
            ("C6a_bimodal_extremes", (0.50, 0.00, 0.00, 0.50)),
            ("C6b_bimodal_near_extremes", (0.45, 0.05, 0.05, 0.45)),
            ("C7_non_adjacent_0_2", (0.50, 0.00, 0.50, 0.00)),
            ("C7b_non_adjacent_1_3", (0.00, 0.50, 0.00, 0.50)),
            ("flat_3bin_0", (0.34, 0.33, 0.33, 0.00)),
            ("flat_3bin_1", (0.33, 0.34, 0.33, 0.00)),
            ("flat_3bin_2", (0.00, 0.33, 0.34, 0.33)),
            ("weak_interior_k1", (0.25, 0.49, 0.23, 0.03)),
            ("weak_interior_k2", (0.03, 0.23, 0.49, 0.25)),
            ("high_opposite_k1", (0.22, 0.50, 0.22, 0.06)),
            ("high_opposite_k2", (0.06, 0.22, 0.50, 0.22)),
        )
        for label, p in blocked_cases:
            with self.subTest(case=label):
                resp = with_both_scores(p, confidence=0.90)
                m = score_metrics(resp["answers"]["complexity"])
                self.assertIs(m["concentrated"], False)
                self.assert_unassigned(
                    route(self.task, self.catalog, resp),
                    "needs_review",
                    "score_distribution_uncertain",
                )


if __name__ == "__main__":
    unittest.main()
