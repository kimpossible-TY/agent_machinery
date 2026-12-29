"""Cross-check all eight gate conditions and bounded traces with the Lean tables."""

import csv
import json
import unittest
from dataclasses import replace
from itertools import product
from pathlib import Path

from omb_runner.review_decision import Action, Budget, Evidence, Progress, decide

ORACLE = Path(__file__).resolve().parents[1] / "verification" / "oracle"
CLEAN = Evidence(*([True] * 8))
INPUTS = {
    "clean": CLEAN,
    "repair": replace(CLEAN, legacy_allows=False, no_should_fix=False),
    "unverified": replace(CLEAN, no_required_unverified=False),
}


def simulate(initial: Budget, events):
    budget = initial
    phase = "reviewing"
    for seq, event in enumerate(events):
        if event == "resume" and phase == "awaitingVerification":
            phase = "reviewing"
            continue
        if event == "drift" and phase == "ready":
            # Publication was only proposed by decide as RECHECK_PUBLICATION.
            # A candidate or base change before publication reopens review in
            # the same budget epoch without refunding any reservation.
            phase = "reviewing"
            continue
        if phase != "reviewing" or event in ("drift", "resume"):
            continue
        action = actions_for(INPUTS[event], budget)
        if event == "clean":
            expected = Action.RECHECK_PUBLICATION
        elif event == "unverified":
            expected = Action.VERIFY
        else:
            expected = Action.REPAIR if min(budget.run_remaining, budget.pr_remaining) else Action.STOP
        if action is not expected:
            raise AssertionError((initial, events, seq, event, action, expected))
        if action is Action.REPAIR:
            budget = budget.reserve(str(seq))
        elif action is Action.RECHECK_PUBLICATION:
            phase = "ready"
        elif action is Action.VERIFY:
            phase = "awaitingVerification"
        else:
            phase = "blocked"
    return min(budget.run_remaining, budget.pr_remaining), len(budget.reservations), phase


def actions_for(evidence, budget, history=Progress.ACTIVE):
    return decide(evidence, budget, history, authorized=True, no_fix=False, repairable=True)


class ReviewDecisionOracle(unittest.TestCase):
    def test_missing_evidence_exhausted_budget_and_stall_actions_are_distinct(self):
        self.assertIs(actions_for(INPUTS["unverified"], Budget(2, 2)), Action.VERIFY)
        self.assertIs(actions_for(INPUTS["repair"], Budget(0, 0)), Action.STOP)
        self.assertIs(actions_for(INPUTS["repair"], Budget(1, 1), Progress.STALLED), Action.REPLAN)

    def test_verification_resume_can_reserve_a_repair_without_refunding_budget(self):
        trace = ("unverified", "resume", "repair")
        self.assertEqual(simulate(Budget(1, 2), trace), (0, 1, "reviewing"))
        self.assertEqual(simulate(Budget(3, 2), ("repair", *trace)), (0, 2, "reviewing"))

    def test_verification_resume_allows_final_check_with_no_budget(self):
        self.assertEqual(simulate(Budget(0, 1), ("unverified", "resume", "clean")), (0, 0, "ready"))
        self.assertEqual(simulate(Budget(1, 0), ("unverified", "resume", "repair")), (0, 0, "blocked"))

    def test_clean_drift_repair_spends_the_same_epoch_budget(self):
        self.assertEqual(simulate(Budget(1, 1), ("clean", "drift", "repair")), (0, 1, "reviewing"))
        self.assertEqual(simulate(Budget(1, 1), ("clean", "drift")), (1, 0, "reviewing"))
        self.assertEqual(simulate(Budget(2, 1), ("repair", "clean", "drift", "repair")), (0, 1, "blocked"))
        budget = Budget(1, 1)
        self.assertIs(actions_for(CLEAN, budget), Action.RECHECK_PUBLICATION)
        self.assertIs(actions_for(INPUTS["repair"], budget), Action.REPAIR)
        reserved = budget.reserve("after-drift")
        self.assertEqual(
            (min(reserved.run_remaining, reserved.pr_remaining), len(reserved.reservations)),
            (0, 1),
        )
        self.assertEqual(simulate(Budget(1, 2), ("repair", "clean", "drift", "clean")), (0, 1, "ready"))
        self.assertEqual(
            simulate(Budget(1, 1), ("clean", "drift", "drift", "repair")), (0, 1, "reviewing")
        )
        self.assertEqual(simulate(Budget(1, 1), ("clean", "resume", "repair")), (1, 0, "ready"))
        self.assertEqual(simulate(Budget(0, 1), ("clean", "drift", "repair")), (0, 0, "blocked"))
        self.assertEqual(simulate(Budget(1, 0), ("clean", "drift", "repair")), (0, 0, "blocked"))
        self.assertEqual(simulate(Budget(1, 1), ("repair", "clean", "drift", "repair")), (0, 1, "blocked"))

    def test_resume_only_reopens_a_review_awaiting_verification(self):
        self.assertEqual(simulate(Budget(1, 1), ("unverified", "drift", "repair")), (1, 0, "awaitingVerification"))
        self.assertEqual(simulate(Budget(0, 0), ("repair", "resume", "clean")), (0, 0, "blocked"))
        self.assertEqual(simulate(Budget(1, 1), ("clean", "resume", "repair")), (1, 0, "ready"))

    def test_every_gate_key_once(self):
        bits = {"true": True, "false": False}
        remaining = set(product(bits, repeat=8))
        with (ORACLE / "eligibility.csv").open(newline="") as stream:
            rows = csv.DictReader(stream)
            self.assertEqual(rows.fieldnames, [*Evidence.__dataclass_fields__, "eligible"])
            for row in rows:
                key = tuple(row[field] for field in Evidence.__dataclass_fields__)
                self.assertIn(key, remaining)
                remaining.remove(key)
                self.assertEqual(Evidence(*(bits[s] for s in key)).eligible, bits[row["eligible"]], key)
        self.assertFalse(remaining)

    def test_every_short_repair_trace_for_each_run_and_pr_limit(self):
        symbols = (*INPUTS, "resume", "drift")
        remaining = {(n, trace) for n in range(4) for k in range(5) for trace in product(symbols, repeat=k)}
        caps_by_initial = {n: [] for n in range(4)}
        for run_cap, pr_cap in product(range(4), repeat=2):
            caps_by_initial[min(run_cap, pr_cap)].append(Budget(run_cap, pr_cap))
        self.assertEqual(len(remaining), 3124)
        with (ORACLE / "repair_traces.jsonl").open() as stream:
            for line in stream:
                row = json.loads(line)
                initial, events = row["initial"], tuple(row["events"])
                key = (initial, events)
                self.assertIn(key, remaining)
                remaining.remove(key)
                expected = (row["remaining"], row["used"], row["phase"])
                for budget in caps_by_initial[initial]:
                    self.assertEqual(simulate(budget, events), expected, (budget, events))
        self.assertFalse(remaining)
