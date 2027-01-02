"""End-to-end exercises of the PR policy command and its unittest receipts."""
from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

from omb_runner import integrations, verification_policy

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "runner/scripts/parallel_unittest.py"
spec = importlib.util.spec_from_file_location("parallel_unittest", SCRIPT)
driver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(driver)

CHECK_REVIEW_SPEC = importlib.util.spec_from_file_location(
    "check_review_under_test", ROOT / "runner/verification/check_review.py"
)
check_review = importlib.util.module_from_spec(CHECK_REVIEW_SPEC)
CHECK_REVIEW_SPEC.loader.exec_module(check_review)

REVIEW_VERIFICATION_SPEC = importlib.util.spec_from_file_location(
    "test_review_verification_under_test", ROOT / "runner/test/test_review_verification.py"
)
test_review_verification = importlib.util.module_from_spec(REVIEW_VERIFICATION_SPEC)
REVIEW_VERIFICATION_SPEC.loader.exec_module(test_review_verification)


class ParallelTests(unittest.TestCase):
    def test_observer_discovery_respects_name_filter_and_reports_import_errors(self):
        import test_observer_policy

        loader = unittest.TestLoader()
        loader.testNamePatterns = ["*test_initialize_and_exact_tool_list"]
        selected = loader.loadTestsFromModule(test_observer_policy)
        self.assertEqual(selected.countTestCases(), 1)
        self.assertEqual(loader.errors, [])
        with mock.patch.dict(sys.modules, {"test_paired_events": None}):
            loader.loadTestsFromModule(test_observer_policy)
        self.assertTrue(any("test_paired_events" in err for err in loader.errors))

    def test_duplicate_import_and_fixture_spans(self):
        inventory = [[[m], m + ".same", False] for m in "abac"]
        groups = driver.partition(inventory)
        self.assertIn([0, 1, 2], groups)
        self.assertIn([3], groups)

    def test_custom_suite_spanning_modules_stays_together(self):
        inventory = [
            [["a"], "a.t1", False],
            [["b"], "b.t1", False],
            [["a", "c"], "suite:c.S:a.t2", True],
            [["d"], "d.t1", False],
        ]
        groups = driver.partition(inventory)
        self.assertIn([0, 1, 2], groups)
        self.assertIn([3], groups)

    def test_missing_repeated_or_different_discovery(self):
        inventory = [[[m], m + ".same", False] for m in "abac"]
        parts = [
            dict(
                inventory=inventory,
                completed=g,
                fixture_skipped=[],
                test_skips=[],
                count=len(g),
                events={k: [] for k in driver.EVENTS},
            )
            for g in driver.partition(inventory)
        ]
        result = unittest.TestResult()
        driver.combine(parts, result)
        self.assertEqual(result.testsRun, 4)
        for change in (
            {"completed": [0, 1]},
            {"completed": [0, 1, 0]},
            {"inventory": inventory[:-1]},
            {"events": {}},
            {"count": 1},
            {"fixture_skipped": [[2, "setUpClass (a.T)"]], "completed": [0, 1], "count": 2},
            {"test_skips": None},
        ):
            bad = deepcopy(parts)
            next(p for p in bad if p["count"] == 3).update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                driver.combine(bad, unittest.TestResult())

    def test_combine_accepts_fixture_skip_and_rejects_unbacked_fixture_skip(self):
        inventory = [
            [["a"], "a.T.t1", False],
            [["a"], "a.T.t2", False],
            [["b"], "b.T.t1", False],
            [["c"], "c.T.t1", False],
        ]
        groups = driver.partition(inventory)
        parts = []
        for g in groups:
            if 0 in g:
                parts.append(dict(
                    inventory=inventory,
                    completed=[i for i in g if i != 0],
                    fixture_skipped=[[0, "setUpClass (a.T)"]],
                    test_skips=[],
                    count=len(g) - 1,
                    events={
                        **{k: [] for k in driver.EVENTS},
                        "skipped": [["setUpClass (a.T)", "optional dep"]],
                    },
                ))
            else:
                parts.append(dict(
                    inventory=inventory,
                    completed=g,
                    fixture_skipped=[],
                    test_skips=[],
                    count=len(g),
                    events={k: [] for k in driver.EVENTS},
                ))
        result = unittest.TestResult()
        driver.combine(parts, result)
        self.assertEqual(result.testsRun, 3)
        self.assertEqual(len(result.skipped), 1)

        bad = deepcopy(parts)
        for p in bad:
            if p["fixture_skipped"]:
                p["events"]["skipped"] = []
        with self.assertRaises(ValueError):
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

    def write_test(self, name, source):
        (self.tests / f"test_{name}.py").write_text(textwrap.dedent(source), encoding="utf-8")

    def execute(self, code, base=True, extra_env=None, check_evidence=True):
        env = dict(os.environ, PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"])
        if base:
            env["OMB_DIFF_BASE"] = self.base
        else:
            env.pop("OMB_DIFF_BASE", None)
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(["/bin/sh", "-c", self.command], cwd=self.repo, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=30)
        if check_evidence:
            log = self.root / "test.log"
            log.write_text(proc.stdout)
            evidence = subprocess.run([ROOT / "common-tools/bin/omb-common", "test-log", "--format",
                                       "unittest", "--file", log, "--exit-code", str(proc.returncode)],
                                      capture_output=True, text=True)
            self.assertEqual(evidence.returncode == 0, code == 0, evidence.stdout)
        self.assertEqual(proc.returncode, code, proc.stdout)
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

    def test_replace_ref_cannot_override_pinned_base_driver(self):
        evil = self.root / "evil_driver.py"
        evil.write_text("import sys; print('REPLACED_DRIVER'); sys.exit(42)\n", encoding="utf-8")
        evil_blob = self.git("hash-object", "-w", str(evil))
        orig_blob = self.git("rev-parse", f"{self.base}:runner/scripts/{SCRIPT.name}")
        self.git("replace", orig_blob, evil_blob)
        log = self.execute(0)
        self.assertNotIn("REPLACED_DRIVER", log)
        self.assertIn("worker 1:", log)
        self.assertIn("OK", log)

    def test_custom_suite_run_is_executed(self):
        self.write_test("c", """
            import unittest
            from unittest.suite import _ErrorHolder

            class FailingSuite(unittest.TestSuite):
                def run(self, result, debug=False):
                    result = super().run(result, debug)
                    try:
                        raise AssertionError("custom suite check failed")
                    except AssertionError:
                        import sys
                        result.addFailure(_ErrorHolder("custom suite check"), sys.exc_info())
                    return result

            class Inner(unittest.TestCase):
                def test_inner(self):
                    self.assertTrue(True)

            def load_tests(loader, tests, pattern):
                return FailingSuite(tests)
        """)
        self.commit()
        log = self.execute(1)
        self.assertIn("FAIL: custom suite check", log)
        self.assertIn("custom suite check failed", log)
        self.assertIn("FAILED (failures=1)", log)

    def test_fixture_partial_skip_and_errors_match_unittest(self):
        self.write_test("c", """
            import unittest

            class SkippedClass(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise unittest.SkipTest("class optional dep")

                def test_one(self):
                    self.fail("must not run")

                def test_two(self):
                    self.fail("must not run")
        """)
        self.commit()
        log = self.execute(0)
        self.assertIn("Ran 2 tests", log)
        self.assertIn("OK (skipped=1)", log)

        self.write_test("c", """
            import unittest

            def setUpModule():
                raise unittest.SkipTest("module optional dep")

            class M(unittest.TestCase):
                def test_one(self):
                    self.fail("must not run")
        """)
        self.commit()
        log = self.execute(0)
        self.assertIn("Ran 2 tests", log)
        self.assertIn("OK (skipped=1)", log)

        self.write_test("c", """
            import unittest

            class BadClass(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise AssertionError("class setup boom")

                def test_one(self):
                    pass
        """)
        self.commit()
        log = self.execute(1)
        self.assertIn("ERROR: setUpClass (test_c.BadClass)", log)
        self.assertIn("AssertionError: class setup boom", log)
        self.assertIn("FAILED (errors=1)", log)

        self.write_test("c", """
            import unittest

            def setUpModule():
                raise RuntimeError("module setup boom")

            class BadModule(unittest.TestCase):
                def test_one(self):
                    pass
        """)
        self.commit()
        log = self.execute(1)
        self.assertIn("ERROR: setUpModule (test_c)", log)
        self.assertIn("RuntimeError: module setup boom", log)
        self.assertIn("FAILED (errors=1)", log)

    def test_partial_fixture_skip_with_single_passing_test_succeeds(self):
        (self.tests / "test_b.py").unlink()
        self.write_test("c", """
            import unittest

            class SkippedClass(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise unittest.SkipTest("class optional dep")

                def test_one(self):
                    self.fail("must not run")
        """)
        self.commit()
        log = self.execute(0)
        self.assertIn("Ran 1 test", log)
        self.assertIn("OK (skipped=1)", log)

    def test_subtest_skips_do_not_mask_executed_tests(self):
        self.write_test("b", """
            import unittest

            class T(unittest.TestCase):
                def test_body(self):
                    for n in (1, 2):
                        with self.subTest(n=n):
                            self.skipTest("optional subtest")
        """)
        self.commit()
        log = self.execute(0)
        self.assertIn("Ran 2 tests", log)
        self.assertIn("OK (skipped=2)", log)

    def test_partial_custom_suite_run_is_rejected(self):
        self.write_test("c", """
            import unittest

            class PartialSuite(unittest.TestSuite):
                def run(self, result, debug=False):
                    for test in list(self)[:2]:
                        test(result)
                    return result

            class T(unittest.TestCase):
                def test_one(self):
                    pass

                def test_two(self):
                    pass

                def test_three(self):
                    pass

            def load_tests(loader, tests, pattern):
                return PartialSuite(loader.loadTestsFromTestCase(T))
        """)
        self.commit()
        self.assertNotIn("Ran ", self.execute(2, check_evidence=False))

    def test_custom_suite_fixture_skip_is_accounted(self):
        (self.tests / "test_b.py").unlink()
        self.write_test("c", """
            import unittest

            class SkippedClass(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise unittest.SkipTest("class optional dep")

                def test_skipped(self):
                    self.fail("must not run")

            class Good(unittest.TestCase):
                def test_good(self):
                    self.assertTrue(True)

            class Wrapped(unittest.TestSuite):
                pass

            def load_tests(loader, tests, pattern):
                inner = unittest.TestSuite([
                    loader.loadTestsFromTestCase(SkippedClass),
                    loader.loadTestsFromTestCase(Good),
                ])
                return Wrapped(inner)
        """)
        self.commit()
        log = self.execute(0)
        self.assertIn("Ran 2 tests", log)
        self.assertIn("OK (skipped=1)", log)

    def test_all_skipped_via_fixture_is_not_success(self):
        self.write_test("a", """
            import unittest
            class A(unittest.TestCase):
                @classmethod
                def setUpClass(cls):
                    raise unittest.SkipTest("skip a")
                def test_a(self):
                    pass
        """)
        self.write_test("b", """
            import unittest
            def setUpModule():
                raise unittest.SkipTest("skip b")
            class B(unittest.TestCase):
                def test_b(self):
                    pass
        """)
        self.commit()
        self.assertNotIn("Ran ", self.execute(2))

    def test_single_module_setup_error_preserves_traceback(self):
        (self.tests / "test_b.py").unlink()
        self.write_test("a", """
            import unittest
            def setUpModule():
                raise RuntimeError("only module boom")
            class A(unittest.TestCase):
                def test_a(self):
                    pass
        """)
        self.commit()
        log = self.execute(1)
        self.assertIn("ERROR: setUpModule (test_a)", log)
        self.assertIn("RuntimeError: only module boom", log)
        self.assertIn("FAILED (errors=1)", log)

    def test_planner_env_vars_forwarded_to_workers(self):
        planner = self.root / "fake-planner"
        planner.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        planner.chmod(0o755)
        rel_planner = os.path.relpath(planner, self.repo / "runner")
        self.case("a", f"self.assertEqual(os.environ.get('OMB_TASK_PLANNER_BIN'), {str(planner)!r})")
        self.case("b", f"self.assertEqual(os.environ.get('TASK_PLANNER_BIN'), {str(planner)!r})")
        self.commit()
        self.execute(0, extra_env={
            "OMB_TASK_PLANNER_BIN": rel_planner,
            "TASK_PLANNER_BIN": str(planner),
        })

    def test_sibling_lean_binary_visible_without_path_mutation(self):
        sibling_lean = self.root / "lean/bin/lean"
        sibling_lean.parent.mkdir(parents=True)
        sibling_lean.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        sibling_lean.chmod(0o755)
        clean_bin = self.root / "clean-bin"
        clean_bin.mkdir()
        for name, target in (
            ("git", shutil.which("git")),
            ("env", shutil.which("env")),
            ("python3", sys.executable),
        ):
            self.assertIsNotNone(target)
            (clean_bin / name).symlink_to(target)
        self.write_test("a", """
            import os, shutil, unittest
            from pathlib import Path

            class T(unittest.TestCase):
                def test_sibling_lean(self):
                    self.assertIsNone(shutil.which("lean"))
                    fallback = Path(__file__).resolve().parents[3] / "lean/bin/lean"
                    self.assertTrue(fallback.is_file(), str(fallback))
        """)
        self.commit()
        self.execute(0, extra_env={"PATH": str(clean_bin)})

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

    def test_expired_class_skip_cannot_explain_missing_invocation(self):
        self.write_test("c", """
            import unittest
            class First(unittest.TestCase):
                tries = 0
                @classmethod
                def setUpClass(cls):
                    cls.tries += 1
                    if cls.tries == 1:
                        raise unittest.SkipTest('first group only')
                def test_first(self): pass
                def test_later(self): self.fail('second group should execute')
            class Other(unittest.TestCase):
                def test_between(self): pass
            class Omit(unittest.TestSuite):
                def run(self, result, debug=False):
                    return result
            def load_tests(loader, tests, pattern):
                return unittest.TestSuite([First('test_first'), Other('test_between'),
                                           Omit([First('test_later')])])
        """)
        self.commit()
        self.assertNotIn("Ran ", self.execute(2))
        self.case("b", "pass")  # The dirty checkout must enforce the same accounting.
        self.assertNotIn("Ran ", self.execute(2))

    def test_equal_ids_do_not_authorize_replaying_the_other_instance(self):
        self.write_test("c", """
            import unittest
            class Case(unittest.TestCase):
                def test_value(self): self.assertTrue(self.value)
            class Pair(unittest.TestSuite):
                def run(self, result, debug=False):
                    first, second = list(self)
                    first(result)
                    first(result)
                    return result
            def load_tests(loader, tests, pattern):
                first, second = Case('test_value'), Case('test_value')
                first.value, second.value = True, False
                return Pair([first, second])
        """)
        self.commit()
        self.assertNotIn("Ran ", self.execute(2))

    def test_body_and_cleanup_are_one_skipped_invocation(self):
        self.write_test("b", """
            import unittest
            class T(unittest.TestCase):
                def test_body(self):
                    self.addCleanup(self.skipTest, 'cleanup')
                    self.skipTest('body')
        """)
        self.commit()
        log = self.execute(0)
        self.assertIn("unittest-test-skips=1\n", log)
        self.assertIn("OK (skipped=2)", log)

    def test_base_suite_uses_discovered_objects_once_in_serial_order(self):
        marker = self.root / "order"
        self.case("a", f"from pathlib import Path; Path({str(marker)!r}).write_text(str(os.getpid()))")
        self.write_test("b", f"""
            import os, unittest
            from pathlib import Path
            marker = Path({str(marker)!r})
            class T(unittest.TestCase):
                def test_body(self):
                    self.assertEqual(marker.read_text(), str(os.getpid()))
                    self.assertEqual(self.discovered, os.getpid())
            class Pair(unittest.BaseTestSuite):
                def run(self, result):
                    super().run(result)
                    marker.write_text('done')
                    return result
            def load_tests(loader, tests, pattern):
                t = T('test_body')
                t.discovered = os.getpid()
                return Pair([t, t])
        """)
        self.commit()
        log = self.execute(0)
        self.assertIn("Ran 3 tests", log)
        self.assertEqual(marker.read_text(), "done")

    def test_process_dependent_discovery_fails_before_any_execution(self):
        marker = self.root / "must-not-run"
        self.case("a", f"from pathlib import Path; Path({str(marker)!r}).touch()")
        self.write_test("b", f"""
            import os, unittest
            from pathlib import Path
            class T(unittest.TestCase):
                def test_body(self): Path({str(marker)!r}).touch()
            class Wrapped(unittest.TestSuite):
                pass
            def load_tests(loader, tests, pattern):
                if Path(os.environ['HOME']).parent.name == '0':
                    return Wrapped(tests)
                return tests
        """)
        self.commit()
        log = self.execute(2)
        self.assertIn("inconsistent discovery", log)
        self.assertNotIn("Ran ", log)
        self.assertFalse(marker.exists())

    def test_descendant_output_is_forwarded_and_charged_to_the_same_budget(self):
        for output, status in (("print('late child output')", 0), ("print('x' * 16777216)", 2)):
            with self.subTest(status=status):
                command = "import time; time.sleep(0.4); " + output
                self.write_test("b", f"""
                    import subprocess, sys, unittest
                    class T(unittest.TestCase):
                        def test_child(self):
                            subprocess.Popen([sys.executable, '-c', {command!r}])
                """)
                self.commit()
                log = self.execute(status, check_evidence=not status)
                if status:
                    self.assertIn("worker output exceeded 16 MiB limit", log)
                    self.assertLessEqual(len(log.encode()), driver.MAX_LOG_BYTES)
                    self.assertNotIn("Ran ", log)
                else:
                    self.assertLess(log.index("late child output"), log.index("Ran 2 tests"))

    def test_dirty_and_unpinned_runs_use_live_serial_suite(self):
        self.assertNotIn("worker 1:", self.execute(0, base=False))
        self.case("b", "self.fail('dirty edit')")
        log = self.execute(1)
        self.assertNotIn("worker 1:", log)
        self.assertIn("dirty edit", log)

    def test_sigterm_cleans_temporary_directory(self):
        tmp_parent = self.root / "coord-tmp"
        tmp_parent.mkdir()
        self.write_test("b", """
            import time, unittest
            class T(unittest.TestCase):
                def test_wait(self):
                    time.sleep(20)
        """)
        self.commit()
        env = dict(
            os.environ,
            PATH=str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"],
            OMB_DIFF_BASE=self.base,
            TMPDIR=str(tmp_parent),
        )
        proc = subprocess.Popen(
            ["/bin/sh", "-c", self.command],
            cwd=self.repo,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if list(tmp_parent.glob("pr-*/1/started")):
                break
            time.sleep(0.05)
        self.assertTrue(list(tmp_parent.glob("pr-*")), "expected coordinator temp dir before SIGTERM")
        from omb_runner.process_groups import wait_for_process_group
        os.killpg(proc.pid, signal.SIGTERM)
        self.assertTrue(wait_for_process_group(proc, time.monotonic() + 10))
        if proc.stdout is not None:
            proc.stdout.close()
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(list(tmp_parent.glob("pr-*")), [])

    def test_oversized_worker_log_rejected_without_summary(self):
        self.write_test("b", """
            import sys, unittest
            class T(unittest.TestCase):
                def test_big_output(self):
                    chunk = b"x" * 65536
                    for _ in range(257):
                        sys.stdout.buffer.write(chunk)
                    sys.stdout.buffer.flush()
        """)
        self.commit()
        log = self.execute(2, check_evidence=False)
        self.assertIn("worker output exceeded 16 MiB limit", log)
        self.assertNotIn("Ran ", log)

    def test_oversized_worker_log_stops_running_worker(self):
        self.write_test("b", """
            import sys, time, unittest

            class T(unittest.TestCase):
                def test_flood_then_sleep(self):
                    chunk = b"x" * 65536
                    for _ in range(257):
                        sys.stdout.buffer.write(chunk)
                    sys.stdout.buffer.flush()
                    time.sleep(20)
        """)
        self.commit()
        started = time.monotonic()
        log = self.execute(2, check_evidence=False)
        self.assertLess(time.monotonic() - started, 10)
        self.assertIn("worker output exceeded 16 MiB limit", log)
        self.assertNotIn("Ran ", log)

    def test_worker_output_at_budget_fits_final_summary(self):
        total = driver.MAX_LOG_BYTES - driver.final_summary_reserve(self.base) - 128
        self.write_test("b", f"""
            import sys, unittest

            class T(unittest.TestCase):
                def test_big_output(self):
                    chunk = b"x" * 65536
                    remaining = {total}
                    while remaining > 0:
                        piece = chunk[:min(len(chunk), remaining)]
                        sys.stdout.buffer.write(piece)
                        remaining -= len(piece)
                    sys.stdout.buffer.flush()
        """)
        self.commit()
        log = self.execute(0)
        self.assertIn("Ran 2 tests", log)

    def test_near_limit_output_with_final_summary_is_rejected(self):
        total = driver.MAX_LOG_BYTES - 100
        self.write_test("b", f"""
            import sys, unittest

            class T(unittest.TestCase):
                def test_big_output(self):
                    chunk = b"x" * 65536
                    remaining = {total}
                    while remaining > 0:
                        piece = chunk[:min(len(chunk), remaining)]
                        sys.stdout.buffer.write(piece)
                        remaining -= len(piece)
                    sys.stdout.buffer.flush()
        """)
        self.commit()
        log = self.execute(2, check_evidence=False)
        self.assertIn("worker output exceeded 16 MiB limit", log)
        self.assertNotIn("Ran ", log)


class ElanEnvPropagationTests(unittest.TestCase):
    def test_check_review_and_compiled_probe_forward_elan_home(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            fake_bin = base / "bin"
            fake_bin.mkdir()
            lean = fake_bin / "lean"
            expected_elan = str(base / "elan")
            lean.write_text(
                f"#!{sys.executable}\n"
                "import os, sys\n"
                f"if os.environ.get('ELAN_HOME') != {expected_elan!r}:\n"
                "    sys.stderr.write(f\"bad ELAN_HOME={os.environ.get('ELAN_HOME')!r}\\n\")\n"
                "    raise SystemExit(3)\n"
                "if '--version' in sys.argv:\n"
                "    print('Lean (version 4.24.0, test)')\n"
                "    raise SystemExit(0)\n"
                "if '--print-prefix' in sys.argv:\n"
                f"    print({str(base)!r})\n"
                "    raise SystemExit(0)\n"
                "print('ok')\n",
                encoding="utf-8",
            )
            lean.chmod(0o755)

            env_patch = {
                "PATH": str(fake_bin) + os.pathsep + os.environ["PATH"],
                "HOME": str(base / "tmp-home"),
                "ELAN_HOME": expected_elan,
            }
            # 1. check_review.check forwards ELAN_HOME into lean --version / --print-prefix
            root = base / "candidate"
            trusted = base / "trusted"
            build_tmp = base / "work"
            import shutil
            shutil.copytree(ROOT / "runner/verification", root)
            shutil.copytree(ROOT / "runner/verification", trusted)
            build_tmp.mkdir()
            with mock.patch.object(check_review, "HERE", trusted), mock.patch.dict(os.environ, env_patch):
                # Fails later only because fake lean doesn't emit theorem axioms;
                # getting past version check proves ELAN_HOME reached lean.
                with self.assertRaisesRegex(ValueError, "unexpected proof output|missing or unexpected theorem"):
                    check_review.check(root, build_tmp)

            # 2. test_review_verification.ReviewVerificationWithLean._compiled_probe forwards ELAN_HOME
            case = test_review_verification.ReviewVerificationWithLean("test_either_limit_bounds_the_replay")
            case.tmp = build_tmp
            with mock.patch.dict(os.environ, env_patch):
                self.assertEqual(case._compiled_probe("#check True\n"), ["ok"])


if __name__ == "__main__":
    unittest.main()
