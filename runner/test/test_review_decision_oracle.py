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


def simulate(initial, events):
    budget = Budget(initial, initial)
    phase = "reviewing"
    for seq, event in enumerate(events):
        if phase != "reviewing" or event in ("drift", "resume"):
            continue
        action = decide(
            INPUTS[event], budget, Progress.ACTIVE, authorized=True, no_fix=False, repairable=True
        )
        if event == "clean":
            expected = Action.RECHECK_PUBLICATION
        elif event == "unverified":
            expected = Action.VERIFY
        else:
            expected = Action.REPAIR if budget.pr_remaining else Action.STOP
        if action is not expected:
            raise AssertionError((initial, events, seq, event, action, expected))
        if action is Action.REPAIR:
            budget = budget.reserve(str(seq))
        elif action is Action.RECHECK_PUBLICATION:
            phase = "ready"
        else:
            phase = "blocked"
    return budget.pr_remaining, len(budget.reservations), phase


def actions_for(evidence, budget, history=Progress.ACTIVE):
    return decide(evidence, budget, history, authorized=True, no_fix=False, repairable=True)


class ReviewDecisionOracle(unittest.TestCase):
    def test_missing_evidence_exhausted_budget_and_stall_actions_are_distinct(self):
        self.assertIs(actions_for(INPUTS["unverified"], Budget(2, 2)), Action.VERIFY)
        self.assertIs(actions_for(INPUTS["repair"], Budget(0, 0)), Action.STOP)
        self.assertIs(actions_for(INPUTS["repair"], Budget(1, 1), Progress.STALLED), Action.REPLAN)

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

    def test_every_short_repair_trace_once(self):
        symbols = (*INPUTS, "resume", "drift")
        remaining = {(n, trace) for n in range(4) for k in range(5) for trace in product(symbols, repeat=k)}
        self.assertEqual(len(remaining), 3124)
        with (ORACLE / "repair_traces.jsonl").open() as stream:
            for line in stream:
                row = json.loads(line)
                key = (row["initial"], tuple(row["events"]))
                self.assertIn(key, remaining)
                remaining.remove(key)
                self.assertEqual(simulate(*key), (row["remaining"], row["used"], row["phase"]), key)
        self.assertFalse(remaining)
