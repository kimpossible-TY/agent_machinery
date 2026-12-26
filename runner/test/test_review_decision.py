import unittest
from dataclasses import replace
from itertools import product

from omb_runner.review_decision import (
    Action,
    Budget,
    Evidence,
    Progress,
    Round,
    decide,
    progress,
)

GOOD = Evidence(*([True] * 8))
FIX = replace(GOOD, legacy_allows=False, no_should_fix=False)
DEFAULT_BUDGET = Budget(2, 2)


def proposal(evidence, budget=DEFAULT_BUDGET, history=Progress.ACTIVE, **kwargs):
    options = {"authorized": True, "no_fix": False, "repairable": True}
    return decide(evidence, budget, history, **{**options, **kwargs})


def row(head, opened="", closed="", base="base", complete=True):
    return Round(base, head, frozenset(opened), frozenset(closed), complete, repair_id=head)


class ReviewDecision(unittest.TestCase):
    def test_no_legacy_override_or_missing_obligation(self):
        for flags in product((False, True), repeat=8):
            with self.subTest(flags=flags):
                self.assertEqual(proposal(Evidence(*flags)) == Action.RECHECK_PUBLICATION, all(flags))
        for field in GOOD.__dataclass_fields__:
            self.assertFalse(replace(GOOD, **{field: 1}).eligible)
            self.assertEqual(proposal(replace(FIX, **{field: None})), Action.VERIFY)
        self.assertEqual(proposal(replace(GOOD, prior_resolved=False)), Action.VERIFY)
        self.assertEqual(proposal(replace(FIX, bound=False)), Action.VERIFY)
        self.assertEqual(proposal(replace(FIX, no_required_unverified=False)), Action.VERIFY)
        self.assertEqual(proposal(GOOD, history=Progress.UNKNOWN), Action.VERIFY)

    def test_last_candidate_and_both_limits(self):
        for run, pr in product(range(3), repeat=2):
            budget = Budget(run, pr)
            self.assertEqual(proposal(GOOD, budget), Action.RECHECK_PUBLICATION)
            self.assertEqual(proposal(FIX, budget), Action.REPAIR if run and pr else Action.STOP)
            for options in ({"no_fix": True}, {"authorized": False}, {"repairable": False}):
                self.assertEqual(proposal(FIX, budget, **options), Action.STOP)
        self.assertEqual(proposal(FIX, history=Progress.STALLED), Action.REPLAN)
        self.assertEqual(proposal(FIX, history=Progress.RECURRENT), Action.REPLAN)
        self.assertEqual(proposal(replace(GOOD, legacy_allows=False)), Action.VERIFY)
        self.assertEqual(proposal(replace(GOOD, tests_passed=False), repairable=False), Action.STOP)

    def test_reservations_survive_restarts_and_duplicate_delivery(self):
        budget = Budget(1, 2).reserve("A")
        self.assertIs(budget.reserve("A"), budget)
        with self.assertRaises(ValueError):
            budget.reserve("B")
        new_run = replace(budget, run_remaining=2)
        self.assertEqual(new_run.reserve("A"), new_run)
        last = new_run.reserve("B")
        self.assertEqual((last.run_remaining, last.pr_remaining), (1, 0))
        self.assertEqual(proposal(FIX, last), Action.STOP)
        self.assertEqual(proposal(GOOD, last), Action.RECHECK_PUBLICATION)
        with self.assertRaises(ValueError):
            last.reserve("C")
        for invalid in (-1, True, None):
            with self.assertRaises(ValueError):
                Budget(invalid, 1)

    def test_no_implicit_credit_from_run_or_authorization_replay(self):
        spent = Budget(2, 1).reserve("fix")
        with self.assertRaises(ValueError):
            spent.amend("delta", 2, authorized=False)
        changed = spent.amend("delta", 2, authorized=True).reserve("next")
        self.assertIs(changed.amend("delta", 2, authorized=True), changed)
        self.assertIs(changed.reserve("fix"), changed)
        self.assertEqual((changed.run_remaining, changed.pr_remaining), (0, 1))
        with self.assertRaises(ValueError):
            changed.amend("delta", 3, authorized=True)
        for bad in ("", "   ", 1, True):
            with self.assertRaises(ValueError):
                spent.reserve(bad)

    def test_lineage_progress_and_gaps(self):
        a, b, c = row("a", "123"), row("b", "123"), row("c", "1234")
        for history, expected in [
            ((), Progress.UNKNOWN),
            ((a, b, c), Progress.STALLED),
            ((a, b, replace(c, repair_id=None)), Progress.ACTIVE),
            ((a, b, replace(c, repair_id="b")), Progress.UNKNOWN),
            ((a, b, replace(c, open_ids=frozenset({"  "}))), Progress.UNKNOWN),
            ((a, a, a, b), Progress.ACTIVE),
            ((a, b, replace(c, base="new")), Progress.ACTIVE),
            ((a, b, row("c", "12")), Progress.UNKNOWN),
            ((a, b, row("c", "12", "3")), Progress.ACTIVE),
            ((a, b, replace(c, complete=False)), Progress.UNKNOWN),
            ((a, row("a", "12", "3")), Progress.UNKNOWN),
            ((a, row("b", "12", "2")), Progress.UNKNOWN),
            (
                (row("1", "x"), row("2", "", "x"), row("3", "x"), row("4", "", "x"), row("5", "x")),
                Progress.RECURRENT,
            ),
        ]:
            with self.subTest(history=history):
                self.assertEqual(progress(history), expected)
