"""Lean-free replay of LOG-01 using T10's payloads and command vectors."""
import json
from pathlib import Path
import runpy
import unittest

from omb_runner import test_evidence
from test_required_log_contract import REPLIES, required_cases

DIRECTORY = Path(__file__).resolve().parents[1] / "verification"
CHECK = runpy.run_path(str(DIRECTORY / "check.py"))
DATA = (DIRECTORY / "oracle/required_log.csv").read_bytes()


def read_oracle(data):
    CHECK["check_table"](data)
    oracle = {}
    for line in data.decode("ascii").splitlines()[1:]:
        cmd, timeout, tool, kind, expected = line.split(",")
        oracle[cmd == "true", timeout == "true", tool == "true", kind] = expected == "true"
    return oracle


def differences(oracle, decision):
    result = []
    for key, expected in oracle.items():
        cmd, timeout, tool, kind = key
        report = test_evidence.classify(*REPLIES[kind])
        if decision(cmd, timeout, tool, report) is not expected:
            result.append(key)
    return result


class RequiredLogOracle(unittest.TestCase):
    def test_generator_agrees_with_calls_and_python(self):
        oracle = read_oracle(DATA)
        # These are exactly the vectors exercised by T10 at the three I/O boundaries.
        self.assertEqual(oracle, dict(required_cases()))
        self.assertEqual(differences(oracle, test_evidence.accepts), [])

    def test_missing_duplicate_corrupt_and_flipped_rows(self):
        first, *rows = DATA.splitlines(keepends=True)
        for corrupt in (DATA + rows[0], first + b"".join(rows[1:]), DATA.replace(b",absent,", b",typo,")):
            with self.assertRaises(ValueError):
                read_oracle(corrupt)
        flipped = DATA.replace(b"passed,true\n", b"passed,false\n")
        self.assertEqual(differences(read_oracle(flipped), test_evidence.accepts),
                         [(True, False, True, "passed")])

    def test_mutations_include_denial_of_valid_evidence(self):
        oracle = read_oracle(DATA)
        exit_only = lambda c, t, l, r: c and not t and l
        self.assertEqual(len(differences(oracle, exit_only)), 7)
        self.assertEqual(differences(oracle, lambda *_: False), [(True, False, True, "passed")])

    def test_required_theorem_and_dependency_audit(self):
        manifest = json.loads((DIRECTORY / "theorems.json").read_text(encoding="utf-8"))
        del manifest["RequiredLog.accepts_iff"]
        with self.assertRaises(ValueError):
            CHECK["audit_source"](manifest)
        for axiom in ("sorryAx", "RequiredLog.custom"):
            with self.assertRaises(ValueError):
                CHECK["audit_axioms"](f"'RequiredLog.accepts_iff' depends on axioms: [{axiom}]\n")
