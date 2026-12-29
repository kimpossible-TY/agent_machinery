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
            replace(a, repair_id="z"),
            replace(c, head="d", repair_id="b"),
            row("d", "12"),
            row("d", "1234", "4"),
            replace(c, head="d", open_ids=frozenset({"  "})),
        ]
        recur_tails = [
            row("6", "x", complete=False),
            replace(row("1", "x"), repair_id="z"),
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
        # A strict monotonic supplement to an earlier candidate (extra
        # closure z) is normalized back to that candidate, so it matches
        # the direct form where z was present from the start.
        a_z = replace(a, verified_closed=frozenset({"z"}))
        self.assertEqual(progress((a_z, b, c)), Progress.STALLED)
        self.assertEqual(progress((a, b, c, a_z)), Progress.STALLED)
        r1_z = row("1", "x", "z")
        self.assertEqual(progress((r1_z, *recur[1:])), Progress.RECURRENT)
        self.assertEqual(progress((*recur, r1_z)), Progress.RECURRENT)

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

    def test_history_recovery_from_supplementary_closure_on_same_candidate(self):
        gap = (row("h1", "AB"), row("h2", ""))
        partial = (*gap, row("h2", "", "A"))
        exhausted = Budget(0, 0)
        for history in (gap, partial):
            with self.subTest(history=history):
                self.assertEqual(progress(history), Progress.UNKNOWN)
                self.assertEqual(proposal(GOOD, exhausted, history=progress(history)), Action.VERIFY)
                self.assertEqual(proposal(FIX, history=progress(history)), Action.VERIFY)
        full = row("h2", "", "AB")
        recovered = (*gap, full)
        self.assertEqual(progress(recovered), Progress.ACTIVE)
        self.assertEqual(proposal(GOOD, exhausted, history=progress(recovered)), Action.RECHECK_PUBLICATION)
        self.assertEqual(proposal(FIX, Budget(1, 1), history=progress(recovered)), Action.REPAIR)
        # Idempotent retransmission and sequential partial-then-full delivery
        # neither recount the repair nor erase the earlier observation.
        self.assertEqual(progress((*recovered, full, full)), Progress.ACTIVE)
        self.assertEqual(progress((*partial, full)), Progress.ACTIVE)
        self.assertEqual(progress((*gap, row("h2", "", "Z"))), Progress.UNKNOWN)
        self.assertEqual(
            progress((*recovered, row("h3", "A"), row("h4", "", "A"), row("h5", "A"))),
            Progress.RECURRENT,
        )
        # A closure bound to another candidate/base, a different repair
        # identity, an incomplete record, or a contradictory re-reading of
        # the same candidate never cures the gap.
        for invalid in (
            row("h3", "", "AB"),
            replace(full, base="new"),
            replace(full, repair_id="other"),
            replace(full, complete=False),
            row("h2", "A", "B"),
            replace(row("h2", "", "Z"), verified_closed=frozenset({"A"})),
        ):
            with self.subTest(invalid=invalid):
                history = (row("h1", "AB"), row("h2", ""), invalid)
                if invalid == row("h3", "", "AB"):
                    history = gap + (invalid,)
                self.assertEqual(progress(history), Progress.UNKNOWN)
                self.assertEqual(proposal(GOOD, exhausted, history=progress(history)), Action.VERIFY)
        self.assertEqual(
            progress((row("h1", "AB"), row("h2", "", "Z"), row("h2", "", "AB"))), Progress.UNKNOWN
        )
        # Recovery also works when the candidate carrying the gap is a
        # base-refresh of the same head and repair.
        refreshed_gap = (row("h1", "A"), replace(row("h1", "", base="base"), base="new"))
        refreshed_full = (*refreshed_gap, replace(row("h1", "", "A", base="new"), base="new"))
        self.assertEqual(progress(refreshed_full), Progress.ACTIVE)

    def test_supplementary_closure_is_bound_to_the_candidate_with_the_gap(self):
        h1 = row("h1", "AB")
        h2 = row("h2", "B")
        for base2, base3 in (("base", "base"), ("new", "new"), ("base", "new")):
            h2_variant = replace(h2, base=base2)
            h3 = replace(row("h3", "C"), base=base3)
            cured = replace(row("h3", "C", "AB"), base=base3)
            history = (h1, h2_variant, h3, cured)
            with self.subTest(base2=base2, base3=base3):
                # h3's evidence covers its own gap (B) but cannot erase h2's
                # outstanding obligation (A).
                self.assertEqual(progress(history), Progress.UNKNOWN)
                self.assertEqual(proposal(GOOD, Budget(0, 0), history=progress(history)), Action.VERIFY)
                self.assertEqual(proposal(FIX, history=progress(history)), Action.VERIFY)
                # Each gap can still be cured by its own candidate's closure.
                recovered = (
                    h1,
                    replace(row("h2", "B", "A"), base=base2),
                    replace(row("h3", "C", "B"), base=base3),
                )
                self.assertEqual(progress(recovered), Progress.ACTIVE)
                self.assertEqual(proposal(FIX, Budget(1, 1), history=progress(recovered)), Action.REPAIR)

    def test_replaying_accepted_reports_preserves_the_final_candidate(self):
        opened = row("h1", "AB")
        gap = row("h2")
        partial = row("h2", "", "A")
        full = row("h2", "", "AB")
        refreshed = replace(full, base="new", verified_closed=frozenset())
        for history in (
            (opened, gap, partial, full, partial, gap),
            (opened, gap, partial, full, refreshed, opened, partial, gap, full),
        ):
            with self.subTest(history=history):
                result = progress(history)
                self.assertEqual(result, Progress.ACTIVE)
                self.assertEqual(proposal(GOOD, Budget(0, 0), history=result), Action.RECHECK_PUBLICATION)

    def test_late_closure_after_base_refresh_only_cures_the_original_gap(self):
        opened = row("h1", "AB")
        gap = row("h2")
        partial = row("h2", "", "A")
        full = row("h2", "", "AB")
        refreshed = replace(gap, base="new")
        history = (opened, gap, refreshed, partial)
        self.assertEqual(progress(history), Progress.UNKNOWN)
        # A monotonic supplement bound to the refreshed candidate is valid
        # for that candidate only; it cannot cure the original candidate's
        # outstanding B.  The original candidate's own full closure can.
        refreshed_full = replace(full, base="new")
        self.assertEqual(progress((*history, refreshed_full)), Progress.UNKNOWN)
        self.assertEqual(progress((*history, refreshed_full, full)), Progress.ACTIVE)
        for invalid in (
            replace(full, repair_id="other"),
            row("h2", "B", "A"),
            replace(full, complete=False),
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(progress((*history, invalid)), Progress.UNKNOWN)
                self.assertEqual(progress((*history, invalid, full)), Progress.UNKNOWN)
        result = progress((*history, full, partial, refreshed))
        self.assertEqual(result, Progress.ACTIVE)
        self.assertEqual(proposal(GOOD, Budget(0, 0), history=result), Action.RECHECK_PUBLICATION)
        # A previously unaccepted subset is still a contradictory report.
        self.assertEqual(progress((*history, full, row("h2", "", "B"))), Progress.UNKNOWN)

    def test_late_closure_counts_recurrence_at_the_original_candidate(self):
        opened = row("h1", "A")
        gap = row("h2")
        full = row("h2", "", "A")
        reopened = row("h3", "A", base="new")
        closed_again = row("h4", "", "A", base="new")
        reopened_again = row("h5", "A", base="new")
        result = progress((opened, gap, reopened, closed_again, reopened_again, full))
        self.assertEqual(result, Progress.RECURRENT)
        self.assertEqual(proposal(FIX, history=result), Action.REPLAN)

    def test_stall_counts_empty_front_interval_but_not_empty_empty(self):
        empty_front = (row("1", ""), row("2", "A"), row("3", "A"))
        self.assertEqual(progress(empty_front), Progress.STALLED)
        budget = Budget(1, 1)
        self.assertEqual(proposal(FIX, budget, history=progress(empty_front)), Action.REPLAN)
        for history, expected in [
            ((row("1", "", "x"), row("2", "", "x"), row("3", "x")), Progress.ACTIVE),
            ((row("1", ""), row("2", "A"), row("3", "", "A")), Progress.ACTIVE),
            ((row("1", "A"), row("2", "", "A"), row("3", "A")), Progress.ACTIVE),
            ((row("1", ""), row("2", "A"), row("3", "A", base="new")), Progress.ACTIVE),
            ((row("1", ""), row("2", "A"), replace(row("3", "A"), repair_id=None)), Progress.ACTIVE),
            ((row("1", "A"), row("2", "A"), row("3", "A")), Progress.STALLED),
        ]:
            with self.subTest(history=history):
                self.assertEqual(progress(history), expected)
        resolved = (row("1", ""), row("2", "A"), row("3", "", "A"))
        self.assertEqual(proposal(GOOD, Budget(0, 0), history=progress(resolved)), Action.RECHECK_PUBLICATION)
        # A failed required test starts the first repair even with no findings.
        self.assertEqual(
            proposal(replace(GOOD, tests_passed=False), budget, history=Progress.ACTIVE), Action.REPAIR
        )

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

    def test_monotonic_supplement_after_release_matches_direct_delivery(self):
        # Supplier-order / delivery-order law: for one candidate (same
        # base/head/repair/open, complete, closures disjoint from open),
        # delivering verified_closed in a strict monotonic chain -- even
        # after an intermediate delivery already released the hold, after
        # a later head, or after a base refresh -- must match sending the
        # final set directly, at the candidate's original position.
        direct = (row("h1", "A"), row("h2", "", "AX"))
        nxt = row("h3", "", "AX")
        nxt_b2 = replace(nxt, base="b2")
        direct_next = (*direct, nxt)
        direct_refresh = (*direct, nxt_b2)
        recurrent_direct = (row("1", "", "X"), row("2", "X"), row("3", "", "X"), row("4", "X"))
        cases = [
            # First A releases the hold; A+X afterwards (supplement order).
            (direct, (row("h1", "A"), row("h2", "", "A"), row("h2", "", "AX"))),
            # Chain through the releasing step, not just released-then-final.
            (direct, (row("h1", "A"), row("h2", ""), row("h2", "", "A"), row("h2", "", "AX"))),
            # Final supplement delivered after the next candidate / at the end.
            (direct_next, (row("h1", "A"), row("h2", "", "A"), nxt, row("h2", "", "AX"))),
            (direct_next, (row("h1", "A"), row("h2", "", "A"), row("h2", "", "AX"), nxt)),
            # Base-refresh candidate intervenes before the supplement.
            (direct_refresh, (row("h1", "A"), row("h2", "", "A"), nxt_b2, row("h2", "", "AX"))),
            # Exact retransmission of already-accepted rows stays idempotent.
            (direct, (row("h1", "A"), row("h2", "", "A"), row("h2", "", "AX"), row("h2", "", "A"), row("h2", "", "AX"))),
            # Late extra closure on the first candidate: recurrence still
            # counted at the original position.
            (
                recurrent_direct,
                (row("1", ""), row("2", "X"), row("3", "", "X"), row("4", "X"), row("1", "", "X")),
            ),
        ]
        for direct_form, variant in cases:
            with self.subTest(variant=variant):
                expected = progress(direct_form)
                self.assertIsNot(expected, Progress.UNKNOWN)
                self.assertEqual(progress(variant), expected)
                for evidence in (GOOD, FIX):
                    self.assertEqual(
                        proposal(evidence, Budget(0, 0) if evidence is GOOD else Budget(1, 1), history=progress(variant)),
                        proposal(evidence, Budget(0, 0) if evidence is GOOD else Budget(1, 1), history=expected),
                    )
        self.assertEqual(progress(cases[-1][1]), Progress.RECURRENT)
        self.assertEqual(proposal(FIX, history=progress(cases[-1][1])), Action.REPLAN)
        self.assertEqual(
            proposal(GOOD, Budget(0, 0), history=progress(cases[2][1])), Action.RECHECK_PUBLICATION
        )
        # Negative controls stay UNKNOWN/VERIFY: unobserved regression,
        # unaccepted subset after the full set, changed open/repair,
        # incomplete report, wrong-candidate attribution, other gap unfilled.
        for invalid in (
            (row("h1", "AB"), row("h2", "", "A"), row("h2", ""), row("h2", "", "AB")),
            (row("h1", "AB"), row("h2", "", "AB"), row("h2", "", "A")),
            (row("h1", "AB"), row("h2", "", "A"), row("h2", "C", "AB")),
            (row("h1", "AB"), row("h2", "", "A"), replace(row("h2", "", "AB"), repair_id="other")),
            (row("h1", "AB"), row("h2", "", "A"), row("h2", "", "AB", complete=False)),
            (row("h1", "AB"), row("h2", ""), row("h3", "", "AB")),
            (row("h1", "AB"), row("h2", "B"), row("h3", "", "B")),
            (row("h1", "AB"), row("h2", "", "Z"), row("h2", "", "AB")),
        ):
            with self.subTest(invalid=invalid):
                self.assertEqual(progress(invalid), Progress.UNKNOWN)
                self.assertEqual(proposal(GOOD, Budget(0, 0), history=progress(invalid)), Action.VERIFY)
                self.assertEqual(proposal(FIX, history=progress(invalid)), Action.VERIFY)
