"""End-to-end exercises of the PR policy command and its unittest receipts."""
from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from omb_runner import integrations, verification_policy

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "runner/scripts/parallel_unittest.py"
spec = importlib.util.spec_from_file_location("parallel_unittest", SCRIPT)
driver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(driver)


class ParallelTests(unittest.TestCase):
    def test_duplicate_import_and_fixture_spans(self):
        inventory = [[m, m + ".same"] for m in "abac"]
        groups = driver.partition(inventory)
        self.assertIn([0, 1, 2], groups)
        self.assertIn([3], groups)

    def test_missing_repeated_or_different_discovery(self):
        inventory = [[m, m + ".same"] for m in "abac"]
        parts = [dict(inventory=inventory, completed=g, count=len(g),
                      events={k: [] for k in driver.EVENTS}) for g in driver.partition(inventory)]
        result = unittest.TestResult()
        driver.combine(parts, result)
        self.assertEqual(result.testsRun, 4)
        for change in ({"completed": [0, 1]}, {"completed": [0, 1, 0]},
                       {"inventory": inventory[:-1]}, {"events": {}}, {"count": 1}):
            bad = deepcopy(parts)
            next(p for p in bad if p["count"] == 3).update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                driver.combine(bad, unittest.TestResult())


class CommandTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.tests = self.repo / "runner/test"
        self.tests.mkdir(parents=True)
        self.script = self.repo / "runner/scripts" / SCRIPT.name
        self.script.parent.mkdir()
        self.script.write_bytes(SCRIPT.read_bytes())
        self.git("init", "-q")
        self.case("a", "self.assertNotIn('OMB_DIFF_BASE', os.environ)")
        self.case("b", "self.assertTrue(True)")
        self.base = self.commit()
        policy = json.loads((ROOT / ".omb-runner.json").read_text())["verification_policy"]
        plan = verification_policy.build_plan(policy, stage="pr", changed_paths=["runner/test/test_a.py"])
        self.command, = plan["test_commands"]
        self.assertEqual(integrations.detect_test_log_format(self.command), "unittest")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def commit(self):
        self.git("add", ".")
        self.git("-c", "user.name=Tester", "-c", "user.email=test@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "fixture")
        return self.git("rev-parse", "HEAD")

    def case(self, name, body):
        (self.tests / f"test_{name}.py").write_text(
            "import os, unittest\nclass T(unittest.TestCase):\n    def test_body(self):\n"
            + "        " + body + "\n")

    def execute(self, code, base=True):
        env = dict(os.environ, PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
        if base:
            env["OMB_DIFF_BASE"] = self.base
        else:
            env.pop("OMB_DIFF_BASE", None)
        proc = subprocess.run(["/bin/sh", "-c", self.command], cwd=self.repo, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30)
        log = self.root / "test.log"
        log.write_text(proc.stdout)
        evidence = subprocess.run([ROOT / "common-tools/bin/omb-common", "test-log", "--format",
                                   "unittest", "--file", log, "--exit-code", str(proc.returncode)],
                                  capture_output=True, text=True)
        self.assertEqual(proc.returncode, code, proc.stdout)
        self.assertEqual(evidence.returncode == 0, code == 0, evidence.stdout)
        return proc.stdout

    def test_trusted_driver_new_tests_and_single_summary(self):
        self.script.write_text("raise SystemExit(19)")
        self.case("c", "self.skipTest('fixture')")
        self.commit()
        log = self.execute(0)
        self.assertIn("worker 1:", log)
        self.assertIn("worker 2:", log)
        self.assertEqual(log.count("Ran "), 1)
        self.assertIn("Ran 3 tests", log)
        self.assertIn("OK (skipped=1)", log)

    def test_subtest_failure_is_an_assertion(self):
        self.case("b", "with self.subTest(n=3): self.assertEqual(1, 2)")
        self.commit()
        log = self.execute(1)
        self.assertIn("FAIL: test_body (test_b.T.test_body) (n=3)", log)
        self.assertIn("AssertionError: 1 != 2", log)
        self.assertIn("FAILED (failures=1)", log)

    def test_lost_worker_and_failed_import_are_incomplete(self):
        for body in ("os._exit(0)", "os._exit(7)", "invalid !!!"):
            self.case("b", body)
            self.commit()
            self.assertNotIn("Ran ", self.execute(2))

    def test_all_skipped_is_not_success(self):
        for name in ("a", "b"):
            self.case(name, "self.skipTest('fixture')")
        self.commit()
        self.assertNotIn("Ran ", self.execute(2))

    def test_dirty_and_unpinned_runs_use_live_serial_suite(self):
        self.assertNotIn("worker 1:", self.execute(0, base=False))
        self.case("b", "self.fail('dirty edit')")
        log = self.execute(1)
        self.assertNotIn("worker 1:", log)
        self.assertIn("dirty edit", log)
