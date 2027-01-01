import ast
import importlib
import sys
import types
import unittest
from dataclasses import replace
from pathlib import Path

from omb_runner.review_decision import Action, Budget, Evidence, Progress, Round, decide, progress
from omb_runner.review_convergence import (
    ShadowRound,
    TrustScope,
    VerificationStatus,
    observe,
)

SCOPE = TrustScope("repo-a", "pr-27")
GOOD = Evidence(*([True] * 8))
FIX = replace(GOOD, legacy_allows=False, no_should_fix=False)


def rnd(sequence, candidate, opened="", closed="", *, evidence=FIX, budget=None,
        repair="auto", new_fix=True, status=VerificationStatus.COMPLETE,
        legacy=Action.REPAIR, base="base-1", run="run-1", policy="policy-1",
        authorized=True, no_fix=False, repairable=True, history_complete=True,
        scope=SCOPE):
    if repair == "auto":
        repair = f"fix-{candidate}" if new_fix else None
    return ShadowRound(
        sequence=sequence,
        round_id=f"round-{sequence}",
        candidate_id=candidate,
        base_id=base,
        policy_id=policy,
        run_id=run,
        scope=scope,
        verification_status=status,
        legacy_action=legacy,
        evidence=evidence,
        budget=budget or Budget(2, 2),
        authorized=authorized,
        no_fix=no_fix,
        repairable=repairable,
        new_fix=new_fix,
        repair_id=repair,
        open_ids=frozenset(opened),
        verified_closed=frozenset(closed),
        history_complete=history_complete,
    )


def decision_rounds(rows):
    return tuple(
        Round(row.base_id, row.candidate_id, row.open_ids, row.verified_closed,
              row.verification_status is VerificationStatus.COMPLETE, row.repair_id)
        for row in rows
    )


class ReviewConvergence(unittest.TestCase):
    def assert_matches_decision_per_prefix(self, rows, report):
        for index, obs in enumerate(report.observations):
            expected = progress(decision_rounds(rows[: index + 1]))
            self.assertEqual(obs.progress, expected, (index, rows[: index + 1]))
            if not obs.undetermined:
                row = rows[index]
                self.assertEqual(
                    obs.proposed_action,
                    decide(row.evidence, row.budget, expected,
                           authorized=row.authorized, no_fix=row.no_fix,
                           repairable=row.repairable),
                )
            else:
                self.assertIsNone(obs.proposed_action)

    def test_stall_two_fix_intervals(self):
        report = observe(SCOPE, (
            rnd(0, "a", "123", new_fix=False),
            rnd(1, "b", "123"),
            rnd(2, "c", "1234"),
        ))
        self.assertTrue(report.determinate)
        self.assertEqual([o.net_decrease_per_fix for o in report.observations], [None, 0, -1])
        self.assertEqual(report.observations[-1].consecutive_flat_fixes, 2)
        self.assertEqual(report.observations[-1].progress, Progress.STALLED)
        self.assertEqual(report.observations[-1].proposed_action, Action.REPLAN)
        self.assertEqual(report.cumulative_new_obligations, 4)

    def test_evidence_backed_recurrence_twice(self):
        report = observe(SCOPE, (
            rnd(0, "1", "x", new_fix=False),
            rnd(1, "2", "", "x"),
            rnd(2, "3", "x"),
            rnd(3, "4", "", "x"),
            rnd(4, "5", "x"),
        ))
        self.assertTrue(report.determinate)
        self.assertEqual([o.recurrent_count for o in report.observations], [0, 0, 1, 0, 1])
        self.assertEqual(report.cumulative_recurrences, 2)
        self.assertEqual(report.cumulative_verified_closed, 1)
        self.assertEqual(report.observations[-1].progress, Progress.RECURRENT)
        self.assertEqual(report.observations[-1].proposed_action, Action.REPLAN)

    def test_resume_redelivery_of_same_candidate_not_double_counted(self):
        first = rnd(0, "a", "12", new_fix=False)
        redelivered = replace(rnd(1, "a", "12", new_fix=False), round_id="round-resumed")
        report = observe(SCOPE, (first, redelivered, rnd(2, "b", "1", "2")))
        dup = report.observations[1]
        self.assertFalse(dup.undetermined)
        self.assertIsNone(dup.new_obligations)
        self.assertEqual(report.observations[2].verified_closed_count, 1)
        self.assertEqual(report.cumulative_new_obligations, 2)
        self.assertEqual(report.observations[2].progress, Progress.ACTIVE)

    def test_same_candidate_conflict_and_round_conflict(self):
        report = observe(SCOPE, (
            rnd(0, "a", "12", new_fix=False),
            rnd(1, "a", "123", new_fix=False),
        ))
        self.assertFalse(report.determinate)
        self.assertIn("candidate_conflict", report.undetermined_reasons)
        self.assertIsNone(report.observations[1].proposed_action)
        self.assertIsNone(report.cumulative_new_obligations)

        later = replace(rnd(1, "b", "12"), round_id="round-0")
        report = observe(SCOPE, (rnd(0, "a", "12", new_fix=False), later))
        self.assertIn("round_conflict", report.undetermined_reasons)

    def test_run_and_base_change_do_not_reset_obligations_or_pr_budget(self):
        spent = Budget(2, 2).reserve("fix-a")
        resumed = Budget(3, spent.pr_remaining, reservations=spent.reservations)
        report = observe(SCOPE, (
            rnd(0, "a", "12", budget=spent, new_fix=False),
            rnd(1, "b", "1", "2", budget=resumed, run="run-2", base="base-2"),
        ))
        self.assertTrue(report.determinate, report.undetermined_reasons)
        last = report.observations[-1]
        self.assertEqual(last.verified_closed_count, 1)
        self.assertEqual(last.consecutive_flat_fixes, 0)
        self.assertIsNone(last.net_decrease_per_fix)  # base changed: not comparable per-fix
        self.assertEqual((last.run_remaining, last.pr_remaining), (3, 1))
        self.assertEqual(report.cumulative_new_obligations, 2)

        refunded = replace(resumed, pr_remaining=2)
        report = observe(SCOPE, (
            rnd(0, "a", "12", budget=spent, new_fix=False),
            rnd(1, "b", "1", "2", budget=refunded, run="run-2", base="base-2"),
        ))
        self.assertIn("budget_increased_without_amendment", report.undetermined_reasons)
        self.assertIsNone(report.observations[-1].proposed_action)

    def test_budget_history_cannot_be_replaced_or_refunded(self):
        spent = Budget(2, 2).reserve("old")
        amended = spent.amend("first", 2, authorized=True).amend("second", 1, authorized=True)
        for before, after, reason in (
            (spent, replace(spent, reservations=frozenset({"new"})), "reservation_lost"),
            (spent, replace(spent, reservations=frozenset({"b", "c"})), "reservation_lost"),
            (amended, replace(amended, amendments=amended.amendments[::-1]), "amendment_conflict"),
            (spent, replace(spent, run_remaining=2), "run_budget_increased"),
            (spent, replace(spent, reservations=spent.reservations | {"unbilled"}), "unaccounted_reservation"),
        ):
            with self.subTest(reason=reason):
                report = observe(SCOPE, (rnd(0, "a", "x", budget=before, new_fix=False),
                                         rnd(1, "b", "x", budget=after)))
                self.assertIn(reason, report.undetermined_reasons)
                self.assertIsNone(report.observations[-1].proposed_action)

        resumed = replace(spent, run_remaining=3)
        report = observe(SCOPE, (rnd(0, "a", "x", budget=spent, new_fix=False),
                                 rnd(1, "b", "x", run="other", budget=resumed),
                                 rnd(2, "c", "x", budget=resumed)))
        self.assertIn("run_budget_increased", report.undetermined_reasons)

    def test_amendment_and_reservation_between_observations(self):
        before = Budget(3, 1)
        after = before.amend("approved", 4, authorized=True).reserve("next")
        rows = (rnd(0, "a", "x", budget=before, new_fix=False), rnd(1, "b", "x", budget=after))
        report = observe(SCOPE, rows)
        self.assertTrue(report.determinate, report.undetermined_reasons)
        self.assertEqual(report.observations[-1].proposed_action, Action.REPAIR)

    def test_budget_exhausted_last_verified_candidate(self):
        empty = Budget(0, 0)
        good = observe(SCOPE, (rnd(0, "a", "", evidence=GOOD, budget=empty,
                                      new_fix=False, legacy=Action.STOP),))
        self.assertEqual(good.observations[0].proposed_action, Action.RECHECK_PUBLICATION)
        self.assertTrue(good.observations[0].differs_from_legacy)
        fixable = observe(SCOPE, (rnd(0, "a", "1", budget=empty, new_fix=False),))
        self.assertEqual(fixable.observations[0].proposed_action, Action.STOP)

    def test_no_fix_and_authorization_preserved(self):
        denied = observe(SCOPE, (rnd(0, "a", "1", authorized=False, new_fix=False),))
        self.assertEqual(denied.observations[0].proposed_action, Action.STOP)
        self.assertFalse(denied.observations[0].authorized)

        no_fix = observe(SCOPE, (rnd(0, "a", "1", no_fix=True, new_fix=False),))
        self.assertEqual(no_fix.observations[0].proposed_action, Action.STOP)

        allowed = observe(SCOPE, (rnd(0, "a", "1", new_fix=False),))
        self.assertEqual(allowed.observations[0].proposed_action, Action.REPAIR)
        self.assertFalse(allowed.observations[0].differs_from_legacy)

    def test_empty_history_and_sequence_gap(self):
        empty = observe(SCOPE, ())
        self.assertFalse(empty.determinate)
        self.assertEqual(empty.undetermined_reasons, ("empty_history",))
        self.assertEqual(empty.observations, ())

        gap = observe(SCOPE, (rnd(0, "a", "1", new_fix=False), rnd(2, "b", "1")))
        self.assertFalse(gap.determinate)
        self.assertIn("sequence_gap_or_out_of_order", gap.undetermined_reasons)
        self.assertIsNone(gap.observations[1].proposed_action)

    def test_unverified_interrupted_and_missing_evidence_are_undetermined(self):
        for status, code in (
            (VerificationStatus.UNVERIFIED, "verification_unverified"),
            (VerificationStatus.INTERRUPTED, "verification_interrupted"),
        ):
            with self.subTest(status=status):
                report = observe(SCOPE, (rnd(0, "a", "", evidence=GOOD, status=status,
                                             new_fix=False, legacy=Action.RECHECK_PUBLICATION),))
                obs = report.observations[0]
                self.assertTrue(obs.undetermined)
                self.assertIn(code, report.undetermined_reasons)
                # A raw-looking pass on incomplete verification proposes nothing.
                self.assertIsNone(obs.proposed_action)
                self.assertEqual(obs.confirmed_open_count, 0)

        missing = observe(SCOPE, (rnd(0, "a", "1", evidence=replace(GOOD, bound=1), new_fix=False),))
        self.assertIn("invalid_evidence", missing.undetermined_reasons)
        self.assertIsNone(missing.observations[0].proposed_action)

    def test_unexplained_disappearance_is_never_closure_or_progress(self):
        # "2" merely stops being mentioned (raw PASS / absent != verified).
        report = observe(SCOPE, (
            rnd(0, "a", "12", new_fix=False),
            rnd(1, "b", "1", evidence=GOOD, legacy=Action.RECHECK_PUBLICATION),
        ))
        obs = report.observations[1]
        self.assertIn("unexplained_disappearance", report.undetermined_reasons)
        self.assertTrue(obs.undetermined)
        self.assertIsNone(obs.verified_closed_count)
        self.assertIsNone(obs.proposed_action)
        self.assertEqual(obs.progress, Progress.UNKNOWN)
        self.assertIsNone(report.cumulative_verified_closed)

        # No trustworthy history before the first round either.
        gapped = observe(SCOPE, (rnd(0, "a", "", evidence=GOOD, history_complete=False,
                                     new_fix=False, legacy=Action.RECHECK_PUBLICATION),))
        self.assertIn("history_incomplete", gapped.undetermined_reasons)
        self.assertIsNone(gapped.observations[0].new_obligations)
        self.assertIsNone(gapped.observations[0].proposed_action)

    def test_scope_and_policy_mismatch_are_undetermined_not_normalized(self):
        foreign = observe(SCOPE, (
            rnd(0, "a", "1", new_fix=False),
            rnd(1, "b", "1", scope=TrustScope("repo-b", "pr-99")),
        ))
        self.assertIn("scope_mismatch", foreign.undetermined_reasons)
        self.assertIsNone(foreign.observations[1].proposed_action)

        policy = observe(SCOPE, (
            rnd(0, "a", "1", new_fix=False),
            rnd(1, "b", "1", policy="policy-2"),
        ))
        self.assertIn("policy_mismatch", policy.undetermined_reasons)

    def test_structural_rejection(self):
        bad_rounds = [
            (replace(rnd(0, "a", "1", new_fix=False), sequence=True),),
            (replace(rnd(0, "a", "1", new_fix=False), candidate_id="  "),),
            (replace(rnd(0, "a", "1", new_fix=False), sequence=-1),),
            (replace(rnd(0, "a", "1", new_fix=False), authorized=1),),
            (replace(rnd(0, "a", "1", new_fix=False), open_ids=["1"]),),
            (replace(rnd(0, "a", "1", new_fix=False), open_ids=frozenset({" "})),),
            (replace(rnd(0, "a", "1", new_fix=False), repair_id="fix-a"),),
        ]
        # repair_id without new_fix is semantic undetermined, not rejection.
        for rounds in bad_rounds[:6]:
            with self.subTest(rounds=rounds):
                with self.assertRaises(ValueError):
                    observe(SCOPE, rounds)
        semantic = observe(SCOPE, bad_rounds[6])
        self.assertIn("repair_id_without_new_fix", semantic.undetermined_reasons)
        with self.assertRaises(ValueError):
            observe(SCOPE, [rnd(0, "a", "1")])
        with self.assertRaises(ValueError):
            TrustScope("", "pr-27")

    def test_inputs_untouched_and_no_side_effect_surface(self):
        rows = (rnd(0, "a", "12", new_fix=False), rnd(1, "b", "1", "2"))
        before = rows[0].budget
        observe(SCOPE, rows)
        self.assertEqual(rows[0].budget, before)

        source = Path(__file__).resolve().parents[1].joinpath(
            "src/omb_runner/review_convergence.py").read_text(encoding="utf-8")
        for token in ("import os", "import sys", "subprocess", "socket", "urllib",
                      "FIX_LOOP", ".reserve(", ".amend(", "open("):
            self.assertNotIn(token, source)
        # The module proposes only through the reused pure decision.
        self.assertIn("from .review_decision import", source)
        self.assertIn("decide(", source)
        self.assertIn("progress(", source)

    def test_initial_verified_closure_recurrence_matches_decision(self):
        # Mirrors test_review_decision's initial-closure history: a closure
        # confirmed before any open sighting seeds recurrence, and the
        # second reopening is RECURRENT (one reopening alone is not).
        report = observe(SCOPE, (
            rnd(0, "1", "", "x", new_fix=False),
            rnd(1, "2", "x"),
            rnd(2, "3", "", "x"),
            rnd(3, "4", "x"),
        ))
        self.assertTrue(report.determinate, report.undetermined_reasons)
        self.assertEqual([o.verified_closed_count for o in report.observations], [1, 0, 1, 0])
        self.assertEqual([o.recurrent_count for o in report.observations], [0, 1, 0, 1])
        self.assertEqual(report.cumulative_verified_closed, 1)
        self.assertEqual(report.cumulative_recurrences, 2)
        self.assertEqual(report.cumulative_new_obligations, 0)
        last = report.observations[-1]
        self.assertEqual(last.progress, Progress.RECURRENT)
        self.assertEqual(last.proposed_action, Action.REPLAN)

        single = observe(SCOPE, (
            rnd(0, "1", "", "x", new_fix=False),
            rnd(1, "2", "", "x"),
            rnd(2, "3", "x"),
        ))
        self.assertTrue(single.determinate, single.undetermined_reasons)
        self.assertEqual(single.observations[-1].progress, Progress.ACTIVE)

        # An incomplete tail after the initial recurrence still taints.
        tailed = observe(SCOPE, (
            rnd(0, "1", "", "x", new_fix=False),
            rnd(1, "2", "x"),
            rnd(2, "3", "", "x"),
            rnd(3, "4", "x"),
            rnd(4, "5", "x", status=VerificationStatus.UNVERIFIED),
        ))
        self.assertFalse(tailed.determinate)
        self.assertEqual(tailed.observations[3].progress, Progress.RECURRENT)
        self.assertEqual(tailed.observations[4].progress, Progress.UNKNOWN)
        self.assertIsNone(tailed.observations[4].proposed_action)
        self.assertIsNone(tailed.cumulative_recurrences)

    def test_unseen_verified_closure_seeds_recurrence(self):
        # Mirrors test_review_decision's unseen-closure history: "x" is
        # confirmed closed without ever being seen open, then reopens twice.
        report = observe(SCOPE, (
            rnd(0, "0", "a", new_fix=False),
            rnd(1, "1", "a", "x"),
            rnd(2, "2", "ax"),
            rnd(3, "3", "a", "x"),
            rnd(4, "4", "ax"),
        ))
        self.assertTrue(report.determinate, report.undetermined_reasons)
        self.assertEqual([o.verified_closed_count for o in report.observations], [0, 1, 0, 1, 0])
        self.assertEqual([o.recurrent_count for o in report.observations], [0, 0, 1, 0, 1])
        self.assertEqual([o.new_obligations for o in report.observations], [1, 0, 0, 0, 0])
        self.assertEqual(report.cumulative_new_obligations, 1)
        self.assertEqual(report.cumulative_verified_closed, 1)
        self.assertEqual(report.cumulative_recurrences, 2)
        last = report.observations[-1]
        self.assertEqual(last.progress, Progress.RECURRENT)
        self.assertEqual(last.proposed_action, Action.REPLAN)

    def test_base_refresh_same_head_and_repair_resets_only_the_stall(self):
        # Mirrors test_review_decision's base-refresh history, including
        # the identical redelivery of the refreshed round.  The refreshed
        # round runs on a new run budget, but the PR budget is preserved.
        refreshed_budget = Budget(3, 2)
        report = observe(SCOPE, (
            rnd(0, "a", "x", new_fix=False),
            rnd(1, "b", "x"),
            rnd(2, "c", "x"),
            rnd(3, "c", "x", base="base-2", budget=refreshed_budget, run="run-2"),
            replace(rnd(4, "c", "x", base="base-2", budget=refreshed_budget,
                        run="run-2"), round_id="round-resumed"),
            rnd(5, "d", "x", base="base-2", budget=refreshed_budget, run="run-2"),
            rnd(6, "e", "x", base="base-2", budget=refreshed_budget, run="run-2"),
        ))
        self.assertTrue(report.determinate, report.undetermined_reasons)
        self.assertEqual(
            [o.progress for o in report.observations],
            [Progress.ACTIVE, Progress.ACTIVE, Progress.STALLED,
             Progress.ACTIVE, Progress.ACTIVE, Progress.ACTIVE, Progress.STALLED],
        )
        self.assertEqual([o.consecutive_flat_fixes for o in report.observations],
                         [0, 1, 2, 0, None, 1, 2])
        refreshed = report.observations[3]
        self.assertIsNone(refreshed.net_decrease_per_fix)  # base changed: not per-fix
        self.assertEqual(refreshed.new_obligations, 0)
        self.assertEqual(refreshed.proposed_action, Action.REPAIR)
        self.assertEqual((refreshed.run_remaining, refreshed.pr_remaining), (3, 2))
        redelivered = report.observations[4]
        self.assertFalse(redelivered.undetermined)
        self.assertIsNone(redelivered.new_obligations)  # redelivery counts nothing
        self.assertEqual(report.cumulative_new_obligations, 1)
        self.assertEqual(report.observations[-1].proposed_action, Action.REPLAN)

    def test_base_refresh_conflicts_are_undetermined(self):
        prefix = (
            rnd(0, "a", "x", new_fix=False),
            rnd(1, "b", "x"),
            rnd(2, "c", "x"),
        )
        cases = [
            # Same repair id moved to a different real head.
            (rnd(3, "d", "x", base="base-2", repair="fix-c"), "repair_reused"),
            # Same head on a new base, but the id was spent on head "b".
            (rnd(3, "c", "x", base="base-2", repair="fix-b"), "repair_reused"),
            # Refreshed round drops the obligation without closure evidence.
            (rnd(3, "c", "", base="base-2"), "unexplained_disappearance"),
            # Refreshed round is not completely verified.
            (rnd(3, "c", "x", base="base-2", status=VerificationStatus.UNVERIFIED),
             "verification_unverified"),
        ]
        for tail, code in cases:
            with self.subTest(code=code, tail=tail.candidate_id):
                report = observe(SCOPE, (*prefix, tail))
                self.assertFalse(report.determinate)
                self.assertIn(code, report.undetermined_reasons)
                self.assertEqual(report.observations[2].progress, Progress.STALLED)
                self.assertEqual(report.observations[3].progress, Progress.UNKNOWN)
                self.assertIsNone(report.observations[3].proposed_action)

        # A refresh is only legitimate immediately after the same head:
        # returning to "c" after an intervening different head reuses the
        # repair id across heads.
        report = observe(SCOPE, (
            *prefix,
            rnd(3, "d", "x", base="base-2"),
            rnd(4, "c", "x", base="base-2"),
        ))
        self.assertFalse(report.determinate)
        self.assertIn("repair_reused", report.undetermined_reasons)
        self.assertIsNone(report.observations[4].proposed_action)

    def test_stall_and_recurrence_tails_are_still_validated(self):
        # Prefixes already STALLED/RECURRENT are reported as such, but a
        # later gap or contradiction still turns the tail UNKNOWN.
        stalled = observe(SCOPE, (
            rnd(0, "a", "123", new_fix=False),
            rnd(1, "b", "123"),
            rnd(2, "c", "1234"),
            rnd(3, "d", "12"),
        ))
        self.assertEqual(stalled.observations[2].progress, Progress.STALLED)
        self.assertEqual(stalled.observations[2].proposed_action, Action.REPLAN)
        self.assertIn("unexplained_disappearance", stalled.undetermined_reasons)
        self.assertEqual(stalled.observations[3].progress, Progress.UNKNOWN)
        self.assertIsNone(stalled.observations[3].proposed_action)

        recurrent = observe(SCOPE, (
            rnd(0, "1", "x", new_fix=False),
            rnd(1, "2", "", "x"),
            rnd(2, "3", "x"),
            rnd(3, "4", "", "x"),
            rnd(4, "5", "x"),
            rnd(5, "6", ""),
        ))
        self.assertEqual(recurrent.observations[4].progress, Progress.RECURRENT)
        self.assertEqual(recurrent.observations[4].proposed_action, Action.REPLAN)
        self.assertIn("unexplained_disappearance", recurrent.undetermined_reasons)
        self.assertEqual(recurrent.observations[5].progress, Progress.UNKNOWN)
        self.assertIsNone(recurrent.observations[5].proposed_action)
        self.assertIsNone(recurrent.cumulative_recurrences)

    def test_flat_count_survives_interval_without_new_repair(self):
        # A round with no new repair and no decrease neither increments
        # nor resets the consecutive-flat count (mirrors progress).
        report = observe(SCOPE, (
            rnd(0, "a", "123", new_fix=False),
            rnd(1, "b", "123"),
            rnd(2, "c", "1234", new_fix=False),
            rnd(3, "d", "1234"),
        ))
        self.assertTrue(report.determinate, report.undetermined_reasons)
        self.assertEqual([o.consecutive_flat_fixes for o in report.observations], [0, 1, 1, 2])
        self.assertEqual(report.observations[-1].progress, Progress.STALLED)

        stalled = observe(SCOPE, (
            rnd(0, "a", "123", new_fix=False),
            rnd(1, "b", "123"),
            rnd(2, "c", "1234"),
            rnd(3, "d", "1234", new_fix=False),
        ))
        self.assertEqual(stalled.observations[-1].consecutive_flat_fixes, 2)
        self.assertEqual(stalled.observations[-1].progress, Progress.STALLED)
        self.assertEqual(stalled.observations[-1].proposed_action, Action.REPLAN)

        # ...but a decrease on such an interval does reset it.
        decreased = observe(SCOPE, (
            rnd(0, "a", "123", new_fix=False),
            rnd(1, "b", "123"),
            rnd(2, "c", "1234"),
            rnd(3, "d", "12", "34", new_fix=False),
        ))
        self.assertEqual(decreased.observations[-1].consecutive_flat_fixes, 0)
        self.assertEqual(decreased.observations[-1].progress, Progress.ACTIVE)

    def test_recurrent_clears_when_all_closed_and_reopen_counts_again(self):
        report = observe(SCOPE, (
            rnd(0, "1", "x", new_fix=False),
            rnd(1, "2", "", "x"),
            rnd(2, "3", "x"),
            rnd(3, "4", "", "x"),
            rnd(4, "5", "x"),
            rnd(5, "6", "", "x"),
            rnd(6, "7", "x"),
            rnd(7, "8", "", "x"),
            rnd(8, "9", "z"),
        ))
        self.assertTrue(report.determinate, report.undetermined_reasons)
        self.assertEqual(
            [o.progress for o in report.observations][-4:],
            [Progress.ACTIVE, Progress.RECURRENT, Progress.ACTIVE, Progress.ACTIVE],
        )
        self.assertEqual(report.cumulative_recurrences, 3)

    def test_history_recovery_from_supplementary_closure_matches_decision(self):
        # #27 history-recovery boundary: a round that drops obligations
        # without closure evidence is pending at its own prefix; only a
        # complete same-candidate (base/head/repair/open) monotonic
        # supplement cures it, without recounting or rewriting that round.
        gap = (rnd(0, "h1", "AB", new_fix=False), rnd(1, "h2", ""))
        partial = (*gap, rnd(2, "h2", "", "A"))
        recovered = (*gap, rnd(2, "h2", "", "AB"))
        sequential = (*partial, rnd(3, "h2", "", "AB"))
        redelivered = (*recovered, rnd(3, "h2", "", "AB"), rnd(4, "h2", "", "AB"))
        recurrent_tail = (
            *recovered, rnd(3, "h3", "A"), rnd(4, "h4", "", "A"), rnd(5, "h5", "A"))
        refreshed = (
            rnd(0, "h1", "A", new_fix=False),
            rnd(1, "h1", "", base="base-2"),
            rnd(2, "h1", "", "A", base="base-2"),
        )
        for rows in (gap, partial, recovered, sequential, redelivered,
                     recurrent_tail, refreshed):
            with self.subTest(rows=[r.candidate_id for r in rows]):
                report = observe(SCOPE, rows)
                self.assert_matches_decision_per_prefix(rows, report)

        for rows in (gap, partial):
            report = observe(SCOPE, rows)
            self.assertFalse(report.determinate)
            self.assertIsNone(report.cumulative_verified_closed)
            dropped = report.observations[1]
            self.assertTrue(dropped.undetermined)
            self.assertIn("unexplained_disappearance", dropped.undetermined_reasons)
            self.assertIsNone(dropped.verified_closed_count)
            self.assertIsNone(dropped.proposed_action)

        report = observe(SCOPE, recovered)
        self.assertTrue(report.determinate, report.undetermined_reasons)
        # The gap round itself is not rewritten to normal by the cure.
        self.assertTrue(report.observations[1].undetermined)
        self.assertEqual(report.observations[1].progress, Progress.UNKNOWN)
        cure = report.observations[2]
        self.assertFalse(cure.undetermined)
        self.assertEqual(cure.progress, Progress.ACTIVE)
        self.assertEqual(cure.verified_closed_count, 2)
        self.assertEqual(report.cumulative_new_obligations, 2)
        self.assertEqual(report.cumulative_verified_closed, 2)
        self.assertEqual(report.cumulative_recurrences, 0)

        # Sequential partial-then-full and identical retransmission add
        # each closure once; the full supplement reports only its delta.
        sequential_report = observe(SCOPE, sequential)
        self.assertTrue(sequential_report.observations[2].undetermined)
        self.assertEqual(sequential_report.observations[3].verified_closed_count, 1)
        self.assertEqual(sequential_report.cumulative_verified_closed, 2)
        redelivered_report = observe(SCOPE, redelivered)
        self.assertEqual(redelivered_report.cumulative_verified_closed, 2)
        self.assertIsNone(redelivered_report.observations[3].verified_closed_count)

        recurrent_report = observe(SCOPE, recurrent_tail)
        self.assertEqual(recurrent_report.observations[-1].progress, Progress.RECURRENT)
        self.assertEqual(recurrent_report.observations[-1].proposed_action, Action.REPLAN)
        self.assertEqual(recurrent_report.cumulative_recurrences, 2)
        self.assertEqual(recurrent_report.cumulative_verified_closed, 2)

        refreshed_report = observe(SCOPE, refreshed)
        self.assertTrue(refreshed_report.determinate, refreshed_report.undetermined_reasons)
        self.assertEqual(refreshed_report.cumulative_verified_closed, 1)

        # The cured candidate is the last verified candidate: its own
        # budget and evidence decide, exactly as in review_decision.
        exhausted = Budget(0, 0)
        for evidence, budget, expected in (
            (GOOD, exhausted, Action.RECHECK_PUBLICATION),
            (FIX, exhausted, Action.STOP),
            (FIX, Budget(1, 1), Action.REPAIR),
        ):
            with self.subTest(expected=expected):
                rows = (*gap, rnd(2, "h2", "", "AB", evidence=evidence,
                                  budget=budget, legacy=Action.STOP))
                report = observe(SCOPE, rows)
                self.assert_matches_decision_per_prefix(rows, report)
                self.assertEqual(report.observations[-1].proposed_action, expected)

    def test_supplementary_closure_that_cannot_cure_stays_undetermined(self):
        gap = (rnd(0, "h1", "AB", new_fix=False), rnd(1, "h2", ""))
        full = rnd(2, "h2", "", "AB")
        cases = [
            # Unrelated closure alone never covers the missing ids.
            (*gap, rnd(2, "h2", "", "Z")),
            # A non-monotonic follow-up after an unrelated supplement.
            (*gap, rnd(2, "h2", "", "Z"), rnd(3, "h2", "", "AB")),
            # Closure bound to another candidate, base or repair id.
            (*gap, rnd(2, "h3", "", "AB")),
            (*gap, replace(full, base_id="base-2")),
            (*gap, replace(full, repair_id="other")),
            # Contradictory re-reading of the same candidate.
            (*gap, rnd(2, "h2", "A", "B")),
            # The supplement itself is not completely verified.
            (*gap, replace(full, verification_status=VerificationStatus.UNVERIFIED)),
            # An unverified round after a full recovery taints the tail
            # without rewriting the recovered observation.
            (*gap, full, rnd(3, "h3", "A", status=VerificationStatus.UNVERIFIED)),
        ]
        for rows in cases:
            with self.subTest(tail=rows[-1].candidate_id, closed=sorted(rows[-1].verified_closed)):
                report = observe(SCOPE, rows)
                self.assertFalse(report.determinate)
                self.assert_matches_decision_per_prefix(rows, report)
                self.assertEqual(report.observations[-1].progress, Progress.UNKNOWN)
                self.assertIsNone(report.observations[-1].proposed_action)
                self.assertIsNone(report.cumulative_verified_closed)
                self.assertTrue(report.observations[1].undetermined)

        # A monotonic supplement that also carries the earlier unrelated
        # closure does cure, and counts every distinct closure once.
        rows = (*gap, rnd(2, "h2", "", "Z"), rnd(3, "h2", "", "ABZ"))
        report = observe(SCOPE, rows)
        self.assert_matches_decision_per_prefix(rows, report)
        self.assertTrue(report.determinate, report.undetermined_reasons)
        self.assertEqual(report.cumulative_verified_closed, 3)

        # History incompleteness is a shadow trust check beyond Round:
        # it must block the cure rather than be normalized away.
        rows = (*gap, replace(full, history_complete=False))
        report = observe(SCOPE, rows)
        self.assertFalse(report.determinate)
        self.assertIn("history_incomplete", report.undetermined_reasons)
        self.assertEqual(report.observations[-1].progress, Progress.UNKNOWN)
        self.assertIsNone(report.observations[-1].proposed_action)
        self.assertTrue(report.observations[1].undetermined)

    def test_two_unexplained_gaps_are_bound_to_the_candidate_that_dropped_them(self):
        # #27 / a25ddd39 boundary: A vanished at h2 and B vanished at h3.
        # A later h3 supplement enumerating both A and B can therefore
        # only be bound to h3's own gap (B); it must not erase h2's A.
        # Every prefix is checked against the real review_decision
        # result, and the shadow metrics/cumulatives must not present
        # the misattributed closures as verified, new, or resolved.
        def main_history(base2="base-1", base3="base-1"):
            return (
                rnd(0, "h1", "AB", new_fix=False),
                rnd(1, "h2", "B", base=base2),
                rnd(2, "h3", "C", base=base3),
                rnd(3, "h3", "C", "AB", base=base3),
            )

        for base2, base3 in (
            ("base-1", "base-1"), ("base-2", "base-2"), ("base-1", "base-2"),
        ):
            with self.subTest(base2=base2, base3=base3):
                rows = main_history(base2, base3)
                report = observe(SCOPE, rows)
                self.assert_matches_decision_per_prefix(rows, report)
                self.assertFalse(report.determinate)
                self.assertIn("unexplained_disappearance", report.undetermined_reasons)
                self.assertIn("progress_unknown", report.undetermined_reasons)
                self.assertEqual(
                    [o.progress for o in report.observations],
                    [Progress.ACTIVE, Progress.UNKNOWN,
                     Progress.UNKNOWN, Progress.UNKNOWN],
                )
                self.assertEqual(
                    [o.proposed_action for o in report.observations],
                    [Action.REPAIR, None, None, None],
                )
                # Confirmed subset only: C stays the sole confirmed open
                # id, but A/B are neither counted closed nor dropped
                # from the unresolved total by the h3 supplement.
                self.assertEqual(
                    [o.confirmed_open_count for o in report.observations],
                    [2, 1, 1, 1],
                )
                self.assertEqual(report.observations[0].new_obligations, 2)
                for obs in report.observations[1:]:
                    self.assertTrue(obs.undetermined)
                    self.assertIsNone(obs.new_obligations)
                    self.assertIsNone(obs.verified_closed_count)
                    self.assertIsNone(obs.recurrent_count)
                    self.assertIsNone(obs.net_decrease_per_fix)
                    self.assertIsNone(obs.consecutive_flat_fixes)
                self.assertIsNone(report.cumulative_new_obligations)
                self.assertIsNone(report.cumulative_verified_closed)
                self.assertIsNone(report.cumulative_recurrences)

        # Re-delivering the misattributed supplement does not cure or
        # double-count it either.
        rows = (*main_history(), rnd(4, "h3", "C", "AB"))
        report = observe(SCOPE, rows)
        self.assert_matches_decision_per_prefix(rows, report)
        self.assertFalse(report.determinate)
        self.assertEqual(report.observations[-1].progress, Progress.UNKNOWN)
        self.assertIsNone(report.observations[-1].verified_closed_count)
        self.assertIsNone(report.cumulative_verified_closed)

        # Supplements differing in the binding dimension must not be
        # misattributed to either gap: only-B leaves A unresolved,
        # only-A is bound to the wrong candidate for A, and a wrong
        # head/base/repair/open set matches neither gap's candidate.
        gap_head = rnd(2, "h3", "C")
        wrong_variants = [
            rnd(3, "h3", "C", "B"),
            rnd(3, "h3", "C", "A"),
            rnd(3, "h4", "C", "AB"),
            replace(rnd(3, "h3", "C", "AB"), base_id="base-2"),
            rnd(3, "h3", "C", "AB", repair="other"),
            rnd(3, "h3", "", "AB"),
        ]
        for tail in wrong_variants:
            with self.subTest(tail=(tail.candidate_id, tail.base_id,
                                    tail.repair_id, sorted(tail.open_ids),
                                    sorted(tail.verified_closed))):
                rows = (rnd(0, "h1", "AB", new_fix=False),
                        rnd(1, "h2", "B"), gap_head, tail)
                report = observe(SCOPE, rows)
                self.assert_matches_decision_per_prefix(rows, report)
                self.assertFalse(report.determinate)
                self.assertEqual(report.observations[-1].progress, Progress.UNKNOWN)
                self.assertIsNone(report.observations[-1].proposed_action)
                self.assertIsNone(report.observations[-1].verified_closed_count)
                self.assertIsNone(report.cumulative_new_obligations)
                self.assertIsNone(report.cumulative_verified_closed)
                self.assertIsNone(report.cumulative_recurrences)

        # The correctly bound form is not rejected: each candidate's
        # supplement cures only its own gap, counts each closure once
        # (identical retransmissions count nothing), and the decision
        # per prefix stays the real review_decision result.
        rows = (
            rnd(0, "h1", "AB", new_fix=False),
            rnd(1, "h2", "B"),
            rnd(2, "h2", "B", "A"),
            rnd(3, "h2", "B", "A"),
            rnd(4, "h3", "C"),
            rnd(5, "h3", "C", "B"),
            rnd(6, "h3", "C", "B"),
        )
        report = observe(SCOPE, rows)
        self.assert_matches_decision_per_prefix(rows, report)
        self.assertTrue(report.determinate, report.undetermined_reasons)
        self.assertEqual(
            [o.progress for o in report.observations],
            [Progress.ACTIVE, Progress.UNKNOWN, Progress.ACTIVE,
             Progress.ACTIVE, Progress.UNKNOWN, Progress.ACTIVE,
             Progress.ACTIVE],
        )
        # Gap rounds keep their own UNKNOWN observation; cures report
        # only the delta they delivered; duplicates report nothing.
        self.assertEqual(
            [o.new_obligations for o in report.observations],
            [2, None, 0, None, None, 0, None],
        )
        self.assertEqual(
            [o.verified_closed_count for o in report.observations],
            [0, None, 1, None, None, 1, None],
        )
        self.assertEqual(
            [o.recurrent_count for o in report.observations],
            [0, None, 0, None, None, 0, None],
        )
        self.assertEqual(report.observations[-1].confirmed_open_count, 1)
        self.assertEqual(report.cumulative_new_obligations, 3)
        self.assertEqual(report.cumulative_verified_closed, 2)
        self.assertEqual(report.cumulative_recurrences, 0)
        self.assertEqual(report.observations[-1].proposed_action, Action.REPAIR)

    def test_stall_counts_empty_front_interval_matches_decision(self):
        # #27 stall-undercount boundary: empty -> {A} is a non-decreasing
        # real-fix interval, while empty -> empty is not counted.
        empty_front = (rnd(0, "1", "", new_fix=False), rnd(1, "2", "A"), rnd(2, "3", "A"))
        report = observe(SCOPE, empty_front)
        self.assert_matches_decision_per_prefix(empty_front, report)
        self.assertTrue(report.determinate, report.undetermined_reasons)
        self.assertEqual([o.consecutive_flat_fixes for o in report.observations], [0, 1, 2])
        self.assertEqual(report.observations[-1].progress, Progress.STALLED)
        self.assertEqual(report.observations[-1].proposed_action, Action.REPLAN)
        self.assertEqual(report.cumulative_new_obligations, 1)

        histories = [
            (rnd(0, "1", "", "x", new_fix=False), rnd(1, "2", "", "x"), rnd(2, "3", "x")),
            (rnd(0, "1", "", new_fix=False), rnd(1, "2", "A"), rnd(2, "3", "", "A")),
            (rnd(0, "1", "A", new_fix=False), rnd(1, "2", "", "A"), rnd(2, "3", "A")),
            (rnd(0, "1", "", new_fix=False), rnd(1, "2", "A"),
             replace(rnd(2, "3", "A"), base_id="base-2")),
            (rnd(0, "1", "", new_fix=False), rnd(1, "2", "A"),
             rnd(2, "3", "A", new_fix=False)),
            (rnd(0, "1", "A", new_fix=False), rnd(1, "2", "A"), rnd(2, "3", "A")),
        ]
        for rows in histories:
            with self.subTest(heads=[r.candidate_id for r in rows]):
                report = observe(SCOPE, rows)
                self.assert_matches_decision_per_prefix(rows, report)
                self.assertEqual(
                    report.observations[-1].progress,
                    Progress.STALLED if rows is histories[-1] else Progress.ACTIVE,
                )

    def test_late_and_replayed_supplements_match_decision_without_recounting(self):
        # #27 / 785ca72 contract: a partial supplement, then the full
        # supplement, then a replay of an already accepted report (the
        # partial, or the gap itself) must not change the reconstructed
        # candidate-order history or recount closures/repairs.
        rows = (
            rnd(0, "h1", "AB", new_fix=False),
            rnd(1, "h2", ""),
            rnd(2, "h2", "", "A"),
            rnd(3, "h2", "", "AB"),
            rnd(4, "h2", "", "A"),
            rnd(5, "h2", ""),
            rnd(6, "h2", "", "AB"),
        )
        report = observe(SCOPE, rows)
        self.assert_matches_decision_per_prefix(rows, report)
        self.assertTrue(report.determinate, report.undetermined_reasons)
        self.assertEqual(
            [o.progress for o in report.observations],
            [Progress.ACTIVE, Progress.UNKNOWN, Progress.UNKNOWN, Progress.ACTIVE,
             Progress.ACTIVE, Progress.ACTIVE, Progress.ACTIVE],
        )
        # Gap/partial snapshots are not rewritten by the later cure.
        for obs in report.observations[1:3]:
            self.assertTrue(obs.undetermined)
            self.assertIsNone(obs.verified_closed_count)
            self.assertIsNone(obs.proposed_action)
        # The full supplement reports only its delta over the partial;
        # replays report nothing and propose from their own delivery.
        self.assertEqual(report.observations[3].verified_closed_count, 1)
        for obs in report.observations[4:]:
            self.assertFalse(obs.undetermined)
            self.assertIsNone(obs.new_obligations)
            self.assertIsNone(obs.verified_closed_count)
            self.assertIsNone(obs.recurrent_count)
            self.assertIsNone(obs.consecutive_flat_fixes)
            self.assertEqual(obs.proposed_action, Action.REPAIR)
        self.assertEqual(report.cumulative_new_obligations, 2)
        self.assertEqual(report.cumulative_verified_closed, 2)
        self.assertEqual(report.cumulative_recurrences, 0)

        # Replays interleaved with a base-refreshed same-head candidate
        # also preserve the final candidate (replay history from
        # test_review_decision, adapted to ShadowRound deliveries).
        rows = (
            rnd(0, "h1", "AB", new_fix=False),
            rnd(1, "h2", ""),
            rnd(2, "h2", "", "A"),
            rnd(3, "h2", "", "AB"),
            rnd(4, "h2", "", base="base-2"),
            rnd(5, "h1", "AB", new_fix=False),
            rnd(6, "h2", "", "A"),
            rnd(7, "h2", ""),
            rnd(8, "h2", "", "AB"),
        )
        report = observe(SCOPE, rows)
        self.assert_matches_decision_per_prefix(rows, report)
        self.assertTrue(report.determinate, report.undetermined_reasons)
        self.assertEqual(report.observations[-1].progress, Progress.ACTIVE)
        self.assertEqual(report.cumulative_new_obligations, 2)
        self.assertEqual(report.cumulative_verified_closed, 2)
        self.assertEqual(report.cumulative_recurrences, 0)

    def test_late_closure_after_base_refresh_only_cures_the_original_gap(self):
        # Mirrors test_review_decision's refreshed-base history through
        # the real ShadowRound delivery path.
        history = (
            rnd(0, "h1", "AB", new_fix=False),
            rnd(1, "h2", ""),
            rnd(2, "h2", "", base="base-2"),
            rnd(3, "h2", "", "A"),
        )
        report = observe(SCOPE, history)
        self.assert_matches_decision_per_prefix(history, report)
        self.assertEqual(report.observations[-1].progress, Progress.UNKNOWN)

        full = rnd(4, "h2", "", "AB")
        # The (base-2, fix-h2, [], COMPLETE) delivery keeps the same
        # input as before, but its contract reading changes: it is not a
        # contradictory report for (base-2, h2).  That candidate's first
        # report retained no hold, yet ``progress`` accepts a complete
        # same-repair/same-open strict-monotonic supplement for a
        # candidate whether it is pending, already released, or never
        # held.  Crucially it is credited only to (base-2, h2): ending
        # there still leaves (base-1, h2)'s B pending, so every prefix
        # is UNKNOWN.  Only the later exactly-attributed (base-1, h2)
        # full supplement cures that hold and turns the last prefix
        # ACTIVE -- the base-2 report alone never closes base-1.
        base2_full = replace(full, base_id="base-2")
        rows = (*history, base2_full)
        report = observe(SCOPE, rows)
        self.assert_matches_decision_per_prefix(rows, report)
        self.assertFalse(report.determinate)
        self.assertEqual(
            [o.progress for o in report.observations],
            [Progress.ACTIVE, Progress.UNKNOWN, Progress.UNKNOWN,
             Progress.UNKNOWN, Progress.UNKNOWN],
        )
        self.assertEqual(
            [o.proposed_action for o in report.observations],
            [Action.REPAIR, None, None, None, None],
        )
        self.assertEqual(
            [o.undetermined for o in report.observations],
            [False, True, True, True, True],
        )
        self.assertEqual(
            [o.verified_closed_count for o in report.observations],
            [0, None, None, None, None],
        )
        self.assertIsNone(report.cumulative_verified_closed)

        rows = (*rows, replace(full, sequence=5, round_id="round-5"))
        report = observe(SCOPE, rows)
        self.assert_matches_decision_per_prefix(rows, report)
        self.assertTrue(report.determinate, report.undetermined_reasons)
        self.assertEqual(
            [o.progress for o in report.observations],
            [Progress.ACTIVE, Progress.UNKNOWN, Progress.UNKNOWN,
             Progress.UNKNOWN, Progress.UNKNOWN, Progress.ACTIVE],
        )
        self.assertEqual(
            [o.proposed_action for o in report.observations],
            [Action.REPAIR, None, None, None, None, Action.REPAIR],
        )
        # The final cure reports only its own delta (B over the accepted
        # partial A); the base-2 closures are credited once, at base-2.
        self.assertEqual(report.observations[-1].new_obligations, 0)
        self.assertEqual(report.observations[-1].verified_closed_count, 1)
        self.assertEqual(report.observations[-1].recurrent_count, 0)
        self.assertEqual(report.cumulative_new_obligations, 2)
        self.assertEqual(report.cumulative_verified_closed, 2)
        self.assertEqual(report.cumulative_recurrences, 0)

        # Negative controls: wrong repair, changed open set, or an
        # unverified supplement contradict their own candidate, so the
        # trailing exact full supplement cannot cure them either.
        for invalid in (
            replace(full, repair_id="other"),
            rnd(4, "h2", "B", "A"),
            replace(full, verification_status=VerificationStatus.UNVERIFIED),
        ):
            with self.subTest(invalid=(invalid.base_id, invalid.repair_id,
                                       sorted(invalid.open_ids),
                                       invalid.verification_status)):
                for rows in ((*history, invalid),
                             (*history, invalid, replace(full, sequence=5, round_id="round-5"))):
                    report = observe(SCOPE, rows)
                    self.assert_matches_decision_per_prefix(rows, report)
                    self.assertFalse(report.determinate)
                    self.assertEqual(report.observations[-1].progress, Progress.UNKNOWN)
                    self.assertIsNone(report.observations[-1].proposed_action)
                    self.assertIsNone(report.cumulative_verified_closed)

        rows = (*history, full, rnd(5, "h2", "", "A"), rnd(6, "h2", "", base="base-2"))
        report = observe(SCOPE, rows)
        self.assert_matches_decision_per_prefix(rows, report)
        self.assertTrue(report.determinate, report.undetermined_reasons)
        self.assertEqual(report.observations[-1].progress, Progress.ACTIVE)
        self.assertEqual(report.cumulative_new_obligations, 2)
        self.assertEqual(report.cumulative_verified_closed, 2)
        self.assertEqual(report.cumulative_recurrences, 0)
        # A previously unaccepted subset is still a contradictory report.
        rows = (*rows, rnd(7, "h2", "", "B"))
        report = observe(SCOPE, rows)
        self.assert_matches_decision_per_prefix(rows, report)
        self.assertFalse(report.determinate)
        self.assertEqual(report.observations[-1].progress, Progress.UNKNOWN)
        self.assertIsNone(report.observations[-1].proposed_action)

    def test_late_supplement_to_released_candidate_matches_early_final_evidence(self):
        # A candidate whose hold was already released accepts a later
        # complete supplement iff base/head/repair/open match exactly
        # and the accepted verified_closed set is retained and strictly
        # grows -- the same rule ``progress`` applies to a never-held
        # candidate.  Its final judgement must equal the history whose
        # candidate carried that same final evidence from the start,
        # without recounting the retained closure.
        late_rows = (
            rnd(0, "h1", "A", new_fix=False),
            rnd(1, "h2", ""),
            rnd(2, "h2", "", "A"),
            rnd(3, "h3", "A"),
            rnd(4, "h2", "", "AZ"),
        )
        early_rows = (
            rnd(0, "h1", "A", new_fix=False),
            rnd(1, "h2", "", "AZ"),
            rnd(2, "h3", "A"),
        )
        late = observe(SCOPE, late_rows)
        early = observe(SCOPE, early_rows)
        self.assert_matches_decision_per_prefix(late_rows, late)
        self.assert_matches_decision_per_prefix(early_rows, early)
        self.assertTrue(late.determinate, late.undetermined_reasons)
        self.assertTrue(early.determinate, early.undetermined_reasons)
        # The late supplement reports only the newly delivered Z.
        self.assertEqual(late.observations[-1].verified_closed_count, 1)
        self.assertEqual(late.observations[-1].new_obligations, 0)
        self.assertEqual(late.observations[-1].recurrent_count, 0)
        for attr in ("progress", "proposed_action"):
            self.assertEqual(getattr(late.observations[-1], attr),
                             getattr(early.observations[-1], attr))
        for attr in ("cumulative_new_obligations",
                     "cumulative_verified_closed", "cumulative_recurrences"):
            self.assertEqual(getattr(late, attr), getattr(early, attr))
        self.assertEqual(
            (late.cumulative_new_obligations,
             late.cumulative_verified_closed, late.cumulative_recurrences),
            (1, 2, 1),
        )

    def test_late_closure_counts_recurrence_at_the_original_candidate(self):
        # The cure for h2 arrives after h3/h4/h5.  It must be credited
        # at h2 in candidate order (so both later reopenings are
        # recurrences), not at its arrival position, and neither the
        # intervening snapshots nor the totals may recount it.
        rows = (
            rnd(0, "h1", "A", new_fix=False),
            rnd(1, "h2", ""),
            rnd(2, "h3", "A", base="base-2"),
            rnd(3, "h4", "", "A", base="base-2"),
            rnd(4, "h5", "A", base="base-2"),
            rnd(5, "h2", "", "A"),
            rnd(6, "h2", "", "A"),
        )
        report = observe(SCOPE, rows)
        self.assert_matches_decision_per_prefix(rows, report)
        self.assertEqual(
            [o.progress for o in report.observations],
            [Progress.ACTIVE, Progress.UNKNOWN, Progress.UNKNOWN, Progress.UNKNOWN,
             Progress.UNKNOWN, Progress.RECURRENT, Progress.RECURRENT],
        )
        for obs in report.observations[1:5]:
            self.assertTrue(obs.undetermined)
            self.assertIsNone(obs.new_obligations)
            self.assertIsNone(obs.verified_closed_count)
            self.assertIsNone(obs.recurrent_count)
            self.assertIsNone(obs.proposed_action)
        cure = report.observations[5]
        self.assertFalse(cure.undetermined)
        self.assertEqual(cure.verified_closed_count, 1)
        self.assertEqual(cure.proposed_action, Action.REPLAN)
        # The duplicate late delivery counts nothing again.
        self.assertIsNone(report.observations[6].verified_closed_count)
        self.assertTrue(report.determinate, report.undetermined_reasons)
        self.assertEqual(report.cumulative_new_obligations, 1)
        self.assertEqual(report.cumulative_verified_closed, 1)
        self.assertEqual(report.cumulative_recurrences, 2)

        # Two gaps cured in reverse arrival order: each supplement is
        # bound to its own candidate, the first late cure leaves the
        # other pending, and totals count each closure once.
        rows = (
            rnd(0, "h1", "AB", new_fix=False),
            rnd(1, "h2", "B"),
            rnd(2, "h3", "C"),
            rnd(3, "h2", "B", "A"),
            rnd(4, "h3", "C", "B"),
        )
        report = observe(SCOPE, rows)
        self.assert_matches_decision_per_prefix(rows, report)
        self.assertEqual(
            [o.progress for o in report.observations],
            [Progress.ACTIVE, Progress.UNKNOWN, Progress.UNKNOWN,
             Progress.UNKNOWN, Progress.ACTIVE],
        )
        self.assertTrue(report.determinate, report.undetermined_reasons)
        self.assertEqual(report.cumulative_new_obligations, 3)
        self.assertEqual(report.cumulative_verified_closed, 2)
        self.assertEqual(report.cumulative_recurrences, 0)

    def test_coexists_with_separate_finder_shadow_module(self):
        # Regression guard for the #14/#27 path collision.  When #14 lands,
        # a completely different Finder-ranking observer occupies the old
        # shadow name.  The convergence module must therefore NOT depend on
        # that name being absent: it must not import or alias it, must not
        # hijack its role, and must keep observing correctly whether the
        # Finder module is present or not.  No file is created at the old
        # paths; coexistence is simulated with an in-memory stub only.
        import omb_runner.review_convergence as convergence

        runner_root = Path(__file__).resolve().parents[1]
        source_path = runner_root / "src/omb_runner/review_convergence.py"
        for new in (
            source_path,
            runner_root / "test/test_review_convergence.py",
            runner_root / "REVIEW_CONVERGENCE.md",
        ):
            self.assertTrue(new.is_file() and not new.is_symlink(), new)
        self.assertEqual(
            convergence.__all__,
            ["ShadowReport", "ShadowRound", "ShadowRoundObservation",
             "TrustScope", "VerificationStatus", "observe"],
        )

        # Dependency boundary, checked on the AST (not doc text): the only
        # first-party import is review_decision, and nothing imports,
        # aliases or reaches for the Finder module under its own name.
        tree = ast.parse(source_path.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    imported.add("." * node.level + (node.module or ""))
                elif node.module:
                    imported.add(node.module)
                imported.update(
                    "." * node.level + (node.module or "") + "." + alias.name
                    for alias in node.names
                )
        self.assertIn(".review_decision", imported)
        self.assertNotIn("review_shadow", imported)
        self.assertNotIn("omb_runner.review_shadow", imported)
        self.assertFalse(
            any("review_shadow" in name for name in imported), imported)

        # Plant a hostile, unrelated Finder-shaped stub under the old name:
        # its observe raises and its report/round types are sentinels.  If
        # convergence imported, aliased or delegated to that name, the
        # assertions below (and the fresh reload) would trip over it.
        sentinel = object()

        def forbidden(*args, **kwargs):
            raise AssertionError("convergence delegated to the Finder module")

        finder = types.ModuleType("omb_runner.review_shadow")
        finder.observe = forbidden
        finder.ShadowReport = sentinel
        finder.ShadowRound = sentinel
        finder.rank_findings = forbidden

        shadow_key = "omb_runner.review_shadow"
        convergence_key = "omb_runner.review_convergence"
        saved_shadow = sys.modules.get(shadow_key)
        saved_convergence = sys.modules.get(convergence_key, convergence)
        package = sys.modules[convergence_key].__package__  # omb_runner
        pkg_module = sys.modules[package]
        saved_pkg_shadow = getattr(pkg_module, "review_shadow", None)
        saved_pkg_convergence = getattr(pkg_module, "review_convergence", None)

        def restore():
            if saved_shadow is None:
                sys.modules.pop(shadow_key, None)
            else:
                sys.modules[shadow_key] = saved_shadow
            sys.modules[convergence_key] = saved_convergence
            if saved_pkg_shadow is None:
                if hasattr(pkg_module, "review_shadow"):
                    delattr(pkg_module, "review_shadow")
            else:
                pkg_module.review_shadow = saved_pkg_shadow
            pkg_module.review_convergence = saved_pkg_convergence or saved_convergence

        self.addCleanup(restore)
        sys.modules[shadow_key] = finder
        pkg_module.review_shadow = finder

        # A fresh import under the Finder module's presence must resolve to
        # the convergence module itself (its own file/API), never the stub.
        sys.modules.pop(convergence_key, None)
        fresh = importlib.import_module(convergence_key)
        self.assertIsNot(fresh, finder)
        self.assertEqual(fresh.__name__, convergence_key)
        self.assertTrue(fresh.__file__.endswith("review_convergence.py"), fresh.__file__)
        self.assertIsNot(fresh.observe, forbidden)
        self.assertIsNot(fresh.ShadowReport, sentinel)
        self.assertIsNot(fresh.ShadowRound, sentinel)
        self.assertIs(pkg_module.review_convergence, fresh)
        self.assertIs(pkg_module.review_shadow, finder)

        # Real convergence behaviour is preserved verbatim alongside the
        # Finder module.  Build rounds through the fresh module's own
        # classes so isinstance checks exercise the reloaded code path.
        def fresh_rnd(sequence, candidate, opened="", *, new_fix=True):
            return fresh.ShadowRound(
                sequence=sequence,
                round_id=f"round-{sequence}",
                candidate_id=candidate,
                base_id="base-1",
                policy_id="policy-1",
                run_id="run-1",
                scope=repl_scope,
                verification_status=fresh.VerificationStatus.COMPLETE,
                legacy_action=Action.REPAIR,
                evidence=FIX,
                budget=Budget(2, 2),
                authorized=True,
                no_fix=False,
                repairable=True,
                new_fix=new_fix,
                repair_id=f"fix-{candidate}" if new_fix else None,
                open_ids=frozenset(opened),
                verified_closed=frozenset(),
                history_complete=True,
            )

        repl_scope = fresh.TrustScope("repo-a", "pr-27")
        report = fresh.observe(repl_scope, (
            fresh_rnd(0, "a", "123", new_fix=False),
            fresh_rnd(1, "b", "123"),
            fresh_rnd(2, "c", "1234"),
        ))
        self.assertTrue(report.determinate, report.undetermined_reasons)
        self.assertEqual([o.net_decrease_per_fix for o in report.observations], [None, 0, -1])
        self.assertEqual(report.observations[-1].consecutive_flat_fixes, 2)
        self.assertEqual(report.observations[-1].progress, Progress.STALLED)
        self.assertEqual(report.observations[-1].proposed_action, Action.REPLAN)
        self.assertEqual(report.cumulative_new_obligations, 4)


if __name__ == "__main__":
    unittest.main()
