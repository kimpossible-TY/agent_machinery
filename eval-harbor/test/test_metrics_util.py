"""Unit tests for omb_harbor.metrics_util."""
from __future__ import annotations

import unittest

from omb_harbor.metrics_util import pass_rate, summarize_pass_rates


class MetricsUtilTests(unittest.TestCase):
    def test_pass_rate_normal_and_zero_total(self):
        self.assertEqual(pass_rate(0, 0), 0.0)
        self.assertAlmostEqual(pass_rate(3, 4), 0.75)

    def test_pass_rate_rejects_invalid_counts(self):
        with self.assertRaises(ValueError):
            pass_rate(-1, 2)
        with self.assertRaises(ValueError):
            pass_rate(0, -1)
        with self.assertRaises(ValueError):
            pass_rate(5, 4)

    def test_summarize_pass_rates(self):
        summary = summarize_pass_rates([True, True, False])
        self.assertEqual(summary["passed"], 2)
        self.assertEqual(summary["total"], 3)
        self.assertAlmostEqual(summary["pass_rate"], 2 / 3)
        self.assertEqual(summarize_pass_rates([]), {"passed": 0, "total": 0, "pass_rate": 0.0})


if __name__ == "__main__":
    unittest.main()
