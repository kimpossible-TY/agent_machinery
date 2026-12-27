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

    def test_progress_validates_tail_after_stall_or_recurrence(self):
        a, b, c = row("a", "123"), row("b", "123"), row("c", "1234")
        recur = (row("1", "x"), row("2", "", "x"), row("3", "x"), row("4", "", "x"), row("5", "x"))
        stalled_tails = [
            replace(c, head="d", complete=False),
            replace(a, verified_closed=frozenset({"z"})),
            replace(c, head="d", repair_id="b"),
            row("d", "12"),
            row("d", "1234", "4"),
            replace(c, head="d", open_ids=frozenset({"  "})),
        ]
        recur_tails = [
            row("6", "x", complete=False),
            row("1", "x", "z"),
            replace(row("6", "x"), repair_id="2"),
            row("6", ""),
            row("6", "x", "x"),
            row("6", "x ", ""),
        ]
        for tail in stalled_tails:
            with self.subTest(kind="stalled", tail=tail):
                h = progress((a, b, c, tail))
                self.assertEqual(h, Progress.UNKNOWN)
                self.assertEqual(proposal(FIX, history=h), Action.VERIFY)
        for tail in recur_tails:
            with self.subTest(kind="recurrent", tail=tail):
                h = progress((*recur, tail))
                self.assertEqual(h, Progress.UNKNOWN)
                self.assertEqual(proposal(FIX, history=h), Action.VERIFY)

    def test_progress_resets_stall_on_base_change_or_resolution_and_recurrent_when_all_closed(self):
        a, b, c = row("a", "123"), row("b", "123"), row("c", "1234")
        d_new = row("d", "1234", base="new")
        e_new = row("e", "1234", base="new")
        f_new = row("f", "1234", base="new")
        recur = (row("1", "x"), row("2", "", "x"), row("3", "x"), row("4", "", "x"), row("5", "x"))
        recur_closed = (*recur, row("6", "", "x"))
        for history, expected in [
            ((a, b, c, d_new), Progress.ACTIVE),
            ((a, b, c, d_new, e_new), Progress.ACTIVE),
            ((a, b, c, d_new, e_new, f_new), Progress.STALLED),
            ((a, b, c, row("d", "12", "34")), Progress.ACTIVE),
            ((a, b, c, row("d", "", "1234")), Progress.ACTIVE),
            ((a, b, c, replace(row("d", "1234"), repair_id=None)), Progress.STALLED),
            (recur_closed, Progress.ACTIVE),
            ((*recur_closed, row("7", "x")), Progress.RECURRENT),
            ((*recur_closed, row("7", "z")), Progress.ACTIVE),
            ((*recur, row("6", "y", "x")), Progress.RECURRENT),
            ((*recur, row("6", "x", base="new")), Progress.RECURRENT),
            ((*recur, replace(recur[-1], base="new")), Progress.RECURRENT),
        ]:
            with self.subTest(history=history):
                self.assertEqual(progress(history), expected)
        self.assertEqual(proposal(GOOD, history=progress((a, b, c, row("d", "", "1234")))), Action.RECHECK_PUBLICATION)
        self.assertEqual(proposal(GOOD, history=progress(recur_closed)), Action.RECHECK_PUBLICATION)

    def test_base_refresh_with_same_head_and_repair_resets_only_the_stall(self):
        a, b, c = row("a", "x"), row("b", "x"), row("c", "x")
        stalled = (a, b, c)
        budget = Budget(3, 3).reserve(b.repair_id).reserve(c.repair_id)
        self.assertEqual(progress(stalled), Progress.STALLED)
        self.assertEqual(proposal(FIX, budget, history=progress(stalled)), Action.REPLAN)
        refreshed = replace(c, base="new")
        history = (*stalled, refreshed, refreshed)
        result = progress(history)
        self.assertEqual(result, Progress.ACTIVE)
        self.assertEqual(proposal(FIX, budget, history=result), Action.REPAIR)
        self.assertEqual(proposal(FIX, budget.reserve("d"), history=result), Action.STOP)

        d, e = row("d", "x", base="new"), row("e", "x", base="new")
        self.assertEqual(progress((*history, d)), Progress.ACTIVE)
        self.assertEqual(progress((*history, d, e)), Progress.STALLED)

    def test_base_refresh_still_rejects_conflicting_or_incomplete_history(self):
        a, b, c = row("a", "x"), row("b", "x"), row("c", "x")
        refreshed = replace(c, base="new")
        for invalid in (
            replace(refreshed, head="d"),
            replace(refreshed, repair_id=b.repair_id),
            replace(refreshed, repair_id=" "),
            replace(refreshed, complete=False),
            replace(refreshed, open_ids=frozenset()),
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(progress((a, b, c, invalid)), Progress.UNKNOWN)

    def test_initial_and_unseen_verified_closures_count_for_recurrence(self):
        initial_recur = (row("1", "", "x"), row("2", "x"), row("3", "", "x"), row("4", "x"))
        self.assertEqual(progress(initial_recur), Progress.RECURRENT)
        self.assertEqual(proposal(FIX, history=progress(initial_recur)), Action.REPLAN)
        self.assertEqual(progress((*initial_recur, row("5", "x", complete=False))), Progress.UNKNOWN)
        self.assertEqual(proposal(FIX, history=progress((*initial_recur, row("5", "x", complete=False)))), Action.VERIFY)
        self.assertEqual(progress((row("1", "", "x"), row("2", "", "x"), row("3", "x"))), Progress.ACTIVE)
        unseen_recur = (row("0", "a"), row("1", "a", "x"), row("2", "ax"), row("3", "a", "x"), row("4", "ax"))
        self.assertEqual(progress(unseen_recur), Progress.RECURRENT)
        self.assertEqual(proposal(FIX, history=progress(unseen_recur)), Action.REPLAN)
