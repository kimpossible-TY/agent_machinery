import itertools
import json
import math
import unittest

from decision_engine.information import evaluate, value
from decision_engine.ordinal import Axis, decide
from decision_engine.statistics import relative_entropy, tilt
from model_selector import advice


def decision(p, other=(0, 1, 0, 0), *, floor=1, score=0., step=.01):
    return decide(Axis(p, score, floor), Axis(other, 0., 1), tail=.2, tolerance=.02, step=step)


class OrdinalTests(unittest.TestCase):
    def test_open_mean_closed_tail_and_support(self):
        actual = decision((.1, 0, .7, .2))
        self.assertEqual(actual["tier"], 3)
        self.assertEqual(actual["review"]["down_kl"], 0.)
        self.assertEqual(decision((.5, 0, .5, 0))["review"]["up_kl"], 0.)
        endpoint = decision((0, 0, .9, .1))["review"]
        self.assertAlmostEqual(endpoint["down_kl"], -math.log(.9))
        self.assertIsNone(endpoint["down_field"])
        locked = decision((0, 0, 1, 0))["review"]
        self.assertIsNone(locked["down_kl"])
        self.assertIsNone(locked["up_kl"])
        self.assertEqual(relative_entropy((0, 1), (1, 0)), math.inf)

    def test_intersection_of_mean_and_tail(self):
        p = (.01, .10, .44, .45)
        review = decision(p)["review"]
        # Solve E=2, q3=.2 and q1^2/(q0*q2)=p1^2/(p0*p2) independently.
        ratio = p[1] ** 2 / (p[0] * p[2])
        a, b = 4 - ratio, -.8 - .6 * ratio
        x = (-b - math.sqrt(b*b - 4*a*.04)) / (2*a)
        q = (x, .2 - 2*x, .6 + x, .2)
        expected = sum(v * math.log(v / u) for v, u in zip(q, p))
        self.assertAlmostEqual(review["down_kl"], expected, places=12)
        h = review["down_field"]
        self.assertEqual(decision(tilt(p, h - 1e-6))["tier"], 2)
        self.assertEqual(decision(tilt(p, h + 1e-6))["tier"], 3)

    def test_two_binding_axes_and_floor(self):
        p = (0, .1, .75, .15)
        single = decision(p)["review"]
        joint = decision(p, p)["review"]
        self.assertAlmostEqual(joint["down_kl"], 2 * single["down_kl"])
        self.assertAlmostEqual(joint["lower_mass"], .85 ** 2)
        self.assertAlmostEqual(joint["mass_min"], .70)
        self.assertAlmostEqual(joint["mass_max"], .85)
        locked = decision(p, p, floor=3)["review"]
        self.assertIsNone(locked["down_kl"])
        self.assertIsNone(locked["down_field"])
        self.assertEqual(locked["lower_mass"], 0.)

    def test_global_up_threshold_and_linear_response(self):
        p = (.2, .7, 0, .1)
        result = decision(p, (0, 0, 1, 0), step=1e-5)
        self.assertEqual(result["tier"], 2)
        axis, _ = result["axes"]
        self.assertAlmostEqual(axis["tilted_mean"], axis["linear_mean"], places=9)
        self.assertAlmostEqual(axis["susceptibility"], .6)
        h = result["review"]["up_field"]
        self.assertGreater(h, 0)
        self.assertAlmostEqual(tilt(p, h)[3], .2)
        self.assertAlmostEqual(result["review"]["up_kl"], relative_entropy((.8, .2), (.9, .1)))

    def test_positive_sub_ulp_mass_on_an_integer_boundary(self):
        for tier in (1, 2):
            for tiny in (5e-324, 1e-24):
                p = [0., 0., 0., tiny]
                p[tier] = 1.
                with self.subTest(tier=tier, tiny=tiny):
                    result = decision(tuple(p))
                    self.assertEqual(result["tier"], tier)
                    self.assertEqual(result["review"]["up_kl"], 0.)
                    self.assertEqual(result["review"]["up_field"], 0.)
                    json.dumps(result, allow_nan=False)

    def test_reported_score_raw_mass_and_ill_conditioned_inputs(self):
        for p, reported in [((0, 0, 1, 0), 2.001), ((0, .01, 1, 0), 0.)]:
            result = decision(p, score=reported)
            self.assertEqual(result["tier"], 3)
            self.assertFalse(result["review"]["aligned"])
            self.assertIsNone(result["review"]["down_kl"])
        json.dumps(decision((1., 0, 0, 5e-324)), allow_nan=False)
        self.assertEqual(tilt((0, .25, .75, 0), 1e308), (0, 0, 1, 0))
        for bad in [(0, 0, 1, -.1), (1, 0), (True, 0, 0, 0), (.9, 0, 0, 0), (1, 0, 0, math.nan)]:
            with self.assertRaises(ValueError):
                decision(bad)
        with self.assertRaises(ValueError):
            decision((0, 1, 0, 0), floor=True)


class InformationTests(unittest.TestCase):
    def test_possible_actions_and_uninformative_experiments(self):
        options = dict(success=1., cost=.25, alpha=.9, aversion=0.)
        p, matrix = (.5, .5), ((0, 4), (2, 0))
        perfect = ((1, 0), (0, 1))
        self.assertAlmostEqual(value(p, matrix, perfect, **options), .75)
        self.assertAlmostEqual(value(p, matrix, ((.5, .5),) * 2, **options), -.25)
        options["success"] = 0.
        self.assertAlmostEqual(value(p, matrix, perfect, **options), -.25)
        for invalid in [((1.,),), ((1.,), (0.,)), ((1.,), (0., 1.))]:
            with self.assertRaises(ValueError):
                value(p, matrix, invalid, **options)

    def test_single_tail_threshold_matches_exhaustive_contingent_policies(self):
        p, matrix = (.7, .3), ((0., 9.), (3., 0.))
        likelihood, success = ((.8, .2), (.1, .9)), .85
        def risk(events):
            return evaluate(events, **advice.RISK)["risk"]

        prior = min(risk(zip(row, p)) for row in matrix)
        signals = [tuple(x * success for x in row) + (1 - success,) for row in likelihood]
        best = min(risk((matrix[rule[j]][i], p[i] * prob)
                        for i, row in enumerate(signals) for j, prob in enumerate(row))
                   for rule in itertools.product((0, 1), repeat=3))
        gain = value(p, matrix, likelihood, success=success, cost=.3, **advice.RISK)
        self.assertAlmostEqual(gain, prior - best - .3)

    def test_floor_asymmetry_and_sensitivity(self):
        inputs = (((0, 1, 0, 0), 1., 1), ((0, .4, .6, 0), 1.6, 3))
        self.assertEqual(advice.belief(inputs, 1.), (0, 0, 0, 1))
        self.assertEqual(advice.assigned(inputs, 1., 3)["mean"], 0)
        self.assertGreater(advice.assigned(inputs, 1., 2)["mean"], 1)
        self.assertEqual(advice.information(inputs, 1., [3])["suggestion"], "retain_review")
