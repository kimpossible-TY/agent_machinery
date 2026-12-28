import os
from pathlib import Path
from types import SimpleNamespace
import tempfile
from unittest.mock import patch

from runner_test_case import IsolatedRunnerTestCase
from omb_runner import capacity, cli_runner
from omb_runner.config import RunnerConfig


class SharedCapacity(IsolatedRunnerTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = RunnerConfig(max_parallel_verifiers=4, max_concurrent_runs=3,
                                   max_subprocess_rss_mb=8192)
        self.enterContext(patch.object(capacity, "owner", return_value="boot"))
        self.db = capacity.connect(self.root)
        self.addCleanup(self.db.close)

    def add(self, job, group="g", kind="verifier", active=0, generation=0):
        self.db.execute("INSERT OR IGNORE INTO quota(bucket,ceiling) VALUES (?,4)", (group,))
        return self.db.execute("""INSERT INTO tickets(pid,owner,job,kind,bucket,active,generation,requested,started,reserved)
            VALUES (?,?,?,?,?,?,?,100,100,?)""", (os.getpid(), "boot", job, kind, group, active,
                                             generation, active * 1536)).lastrowid

    def pick(self, free=25000, now=101, runs=False):
        return capacity.select_ticket(self.db, self.config, free, now, runs)

    def test_other_run_before_nested_work_then_aged_fifo(self):
        self.add("a", active=1)
        extra = self.add("a")
        other = self.add("b")
        self.assertEqual(self.pick()[0], other)
        self.assertEqual(self.pick(now=161)[0], extra)
        self.assertIsNone(self.pick(free=5000))
        self.assertIsNone(self.pick(free=None))
        self.db.execute("UPDATE tickets SET owner='old' WHERE active=1")
        self.assertEqual(self.pick(free=5000)[0], extra)

    def test_serial_group_is_not_expanded_and_does_not_block_other_groups(self):
        self.add("a", "opengateway", active=1)
        self.add("b", "opengateway")
        other = self.add("c", "google")
        self.assertEqual(self.pick()[0], other)
        for job in ("c", "d", "e"):
            self.add(job, active=1)
        self.assertIsNone(self.pick())

    def test_run_limit_and_peak_budget(self):
        key = self.add("a", active=1)
        capacity.finish(self.db, key, None, self.config, 101, 4000)
        self.add("b")
        self.assertIsNone(self.pick(free=7000))
        self.assertEqual(self.pick()[1], 4800)
        for i in range(3):
            self.add(str(i), kind="run", active=1)
        self.add("next", kind="run")
        self.assertIsNone(self.pick(runs=True))

    def test_recovery_rejects_old_success_and_grows_only_after_stable_window(self):
        bad = self.add("a", active=1)
        late = self.add("b", active=1)
        def finish(key, now, status="ok"):
            capacity.finish(self.db, key, SimpleNamespace(status=status, retry_after_sec=20),
                            self.config, now, 50)
        finish(bad, 100, "quota_429")
        self.add("c")
        self.assertIsNone(self.pick(now=119))
        self.assertIsNone(self.pick(now=120))
        finish(late, 121)
        self.assertEqual(self.pick(now=121)[2], 1)
        for now in (122, 123, 124):
            finish(self.add("trial", active=1, generation=1), now)
        self.assertEqual(tuple(self.db.execute("SELECT successes,ceiling FROM quota").fetchone()), (3, 1))
        finish(self.add("trial", active=1, generation=1), 125)
        self.assertEqual(self.db.execute("SELECT ceiling FROM quota").fetchone()[0], 1)
        finish(self.add("trial", active=1, generation=1), 240)
        self.assertEqual(self.db.execute("SELECT ceiling FROM quota").fetchone()[0], 2)

    def test_no_spawn_while_cooling_and_release_on_exception(self):
        with patch.dict(os.environ, OMB_VM_CAPACITY="1"), patch.object(Path, "home", return_value=self.root), \
                patch.object(capacity, "available_mb", return_value=30000):
            with self.assertRaises(RuntimeError):
                with capacity.admit(self.config, "a"):
                    raise RuntimeError("interrupted")
            with capacity.admit(self.config, "a", "worker", "g") as lease:
                lease.result = SimpleNamespace(status="quota_429", retry_after_sec=60)
            req = SimpleNamespace(run_id="b", result_kind="verifier", quota_group="g")
            with patch.object(cli_runner, "_run_admitted_cli") as launch:
                self.assertEqual(cli_runner.run_cli(req, self.config).status, "quota_429")
                launch.assert_not_called()
            db = capacity.connect(self.root / ".local/state/omb-capacity")
            self.addCleanup(db.close)
            self.assertEqual(db.execute("SELECT count(*) FROM tickets").fetchone()[0], 0)

    def test_reviews_ahead_of_new_runs_until_age_limit(self):
        new = self.add("a", "implement", "run")
        review = self.add("b", "merge", "run")
        self.assertEqual(self.pick(runs=True)[0], review)
        self.assertEqual(self.pick(runs=True, now=160)[0], new)

    def test_model_shares_decay_and_lend_idle_slots(self):
        for kind in ("review", "implement"):
            ticket = self.add("x", kind=kind, active=1)
            capacity.finish(self.db, ticket, None, self.config, 110, 0)
        self.assertEqual(capacity.usage(self.db, 410)["review"], 5)
        coding = self.add("a", kind="implement")
        self.assertEqual(self.pick(now=111)[0], coding)
        review = self.add("b", kind="review")
        self.assertEqual(self.pick(now=111)[0], review)
        self.assertEqual(self.pick(now=161)[0], coding)

    def test_run_admission_leaves_model_headroom(self):
        key = self.add("job", kind="run")
        self.assertIsNone(self.pick(5119, runs=True))
        self.assertEqual(self.pick(5120, runs=True)[0], key)
        self.db.execute("INSERT INTO peaks VALUES ('worker',4000)")
        self.assertIsNone(self.pick(8383, runs=True))
        self.assertEqual(self.pick(8384, runs=True)[0], key)


class ProcessOwnership(IsolatedRunnerTestCase):
    def test_zombie_does_not_keep_reserved_memory(self):
        with patch.object(Path, "read_bytes", return_value=b"8 (some) worker) Z " + b"0 " * 20):
            self.assertIsNone(capacity.owner(8))

    def test_separate_process_releases_capacity_on_abrupt_exit(self):
        import subprocess
        import sys
        if not Path("/proc/self/stat").exists():
            self.skipTest("requires Linux procfs")
        child = """
from omb_runner import capacity
from omb_runner.config import RunnerConfig
import os
capacity.available_mb = lambda: 20000
with capacity.admit(RunnerConfig(), "child", "worker", "g"):
    os._exit(0)
"""
        with tempfile.TemporaryDirectory() as home, patch.dict(
            os.environ, HOME=home, OMB_VM_CAPACITY="1", PYTHONPATH=str(Path(capacity.__file__).parents[1])
        ):
            subprocess.run([sys.executable, "-B", "-c", child], check=True, timeout=15)
            db = capacity.connect(Path(home) / ".local/state/omb-capacity")
            self.addCleanup(db.close)
            self.assertEqual(db.execute("SELECT active FROM tickets").fetchone()[0], 1)
            with capacity.transaction(db):
                capacity.select_ticket(db, RunnerConfig(), 20000, 1, False)
            self.assertEqual(db.execute("SELECT count(*) FROM tickets").fetchone()[0], 0)


class WorkloadPolicy(IsolatedRunnerTestCase):
    def test_classification(self):
        run = {"context": {}}
        self.assertEqual(capacity.workload(run, coding=True), "implement")
        self.assertEqual(capacity.workload(run), "review")
        run["context"]["merge_candidate"] = {"sha": "x"}
        self.assertEqual(capacity.workload(run), "merge")
        run["retry_count"] = 1
        self.assertEqual(capacity.workload(run, coding=True), "fix")
        self.assertEqual(capacity.workload(run), "reverify")
