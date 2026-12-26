import itertools
import unittest

from omb_runner import review_closure as closure


class ClosureTest(unittest.TestCase):
    def test_partition_silence_recurrence_and_current_findings_win(self):
        old = {"a": "closed", "b": "still_open", "c": "unclear"}
        for observed, confirmed in itertools.product(range(16), repeat=2):
            mentions, proofs = [{c for n, c in enumerate("abcd") if mask & (1 << n)}
                                for mask in (observed, confirmed)]
            result = closure.evaluate(old, list(mentions) * 2, proofs)
            self.assertEqual(list(result["prior"]), sorted(old))
            for cause, status in result["prior"].items():
                self.assertEqual(status, "still_open" if cause in mentions else
                                 "closed" if cause in proofs else "unclear")
            self.assertEqual(result["new"], sorted(mentions & {"d"}))
            self.assertEqual(result["reopened"], sorted(mentions & {"a"}))
            self.assertEqual(result["unresolved"], sorted((old.keys() - proofs) | mentions))
            self.assertEqual(closure.states(result).keys(), old.keys() | mentions)

    def test_stall_requires_two_consecutive_comparable_changes(self):
        prior = None
        for count, sample, expected in [(3, True, 0), (3, True, 1), (4, True, 2), (3, True, 0),
                                        (3, False, 0), (4, True, 0), (4, True, 1)]:
            comparison = {"unresolved": list(range(count))}
            stats = closure.progress(prior, comparison, eligible=sample)
            self.assertEqual(stats["nondecreasing"], expected)
            self.assertEqual(bool(stats["stall_reason"]), expected >= 2)
            prior = dict(stats, comparison=comparison, sample=sample)
