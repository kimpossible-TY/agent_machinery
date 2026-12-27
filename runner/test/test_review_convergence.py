import unittest
from dataclasses import replace
from pathlib import Path

from omb_runner.review_decision import Action, Budget, Evidence, Progress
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


class ReviewConvergence(unittest.TestCase):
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

    def test_old_shadow_paths_absent_and_new_module_importable(self):
        # Regression guard for the #14/#27 path collision: the convergence
        # module must live only under its new names, with no file, symlink
        # or importable alias left at the old review_shadow paths.
        import importlib.util

        runner_root = Path(__file__).resolve().parents[1]
        for old in (
            runner_root / "src/omb_runner/review_shadow.py",
            runner_root / "test/test_review_shadow.py",
            runner_root / "REVIEW_SHADOW.md",
        ):
            self.assertFalse(old.exists() or old.is_symlink(), old)
        for new in (
            runner_root / "src/omb_runner/review_convergence.py",
            runner_root / "test/test_review_convergence.py",
            runner_root / "REVIEW_CONVERGENCE.md",
        ):
            self.assertTrue(new.is_file() and not new.is_symlink(), new)
        self.assertIsNone(importlib.util.find_spec("omb_runner.review_shadow"))
        self.assertIsNotNone(importlib.util.find_spec("omb_runner.review_convergence"))

        # The rename preserves the public API and the documented paths.
        import omb_runner.review_convergence as convergence

        self.assertEqual(
            convergence.__all__,
            ["ShadowReport", "ShadowRound", "ShadowRoundObservation",
             "TrustScope", "VerificationStatus", "observe"],
        )
        contract = (runner_root / "REVIEW_CONVERGENCE.md").read_text(encoding="utf-8")
        self.assertIn("(src/omb_runner/review_convergence.py)", contract)
        self.assertIn("test_review_convergence", contract)
        self.assertNotIn("review_shadow.py", contract)
        self.assertNotIn("test_review_shadow", contract)


if __name__ == "__main__":
    unittest.main()
