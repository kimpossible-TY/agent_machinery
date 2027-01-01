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

    def test_retry_lanes_share_worker_and_verifier_peaks(self):
        for original, retry in [("implement", "fix"), ("review", "reverify"), ("verifier", "merge")]:
            key = self.add("a", kind=original, active=1)
            capacity.finish(self.db, key, None, self.config, 110, 4000)
            self.add("b", kind=retry)
            self.assertIsNone(self.pick(free=7000))
            self.assertEqual(self.pick()[1], 4800)
            self.db.execute("DELETE FROM tickets")
            self.db.execute("DELETE FROM peaks")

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


class CapacityRecovery(IsolatedRunnerTestCase):
    def test_environment_isolated_and_restored(self):
        from runner_test_case import _isolated_host_tuning
        with patch.dict(os.environ, OMB_VM_CAPACITY="1"):
            with _isolated_host_tuning():
                self.assertNotIn("OMB_VM_CAPACITY", os.environ)
            self.assertEqual(os.environ["OMB_VM_CAPACITY"], "1")

    def test_admission_timeout_is_structured_and_persistent(self):
        from omb_runner import store, state_machine
        from contextlib import closing
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, OMB_VM_CAPACITY="1"), \
                patch.object(Path, "home", return_value=Path(home)), \
                patch.object(capacity, "owner", return_value="boot"), \
                patch.object(capacity, "available_mb", return_value=1):
            config = RunnerConfig(state_dir=Path(home))
            req = SimpleNamespace(run_id="r", result_kind="verifier", quota_group="g")
            with patch.object(capacity.time, "monotonic", side_effect=[0, 1801]):
                result = cli_runner.run_cli(req, config)
            self.assertEqual(result.status, "transient_error")
            self.assertEqual(result.error_detail, "vm_capacity_timeout")
            with closing(store.connect(Path(home) / "run.db")) as conn:
                store.create_run(conn, run_id="r", plan_id="p", task_id="t", repo_root=home,
                                 base_sha="a"*40, context={"task_snapshot": {}})
                with patch.object(capacity.time, "monotonic", side_effect=[0, 1801]), \
                        patch.object(state_machine, "_acquire_run_slot_lock") as lock:
                    paused = state_machine.drive(conn, config, "r", now_fn=lambda: 100)
                lock.assert_not_called()
                self.assertEqual(paused["state"], "PAUSED_QUOTA")
                self.assertEqual(paused["resume_after"], 160)
                with patch.object(state_machine, "drive") as drive:
                    state_machine.resume_run(conn, config, "r", now_fn=lambda: 159)
                    drive.assert_not_called()
                    state_machine.resume_run(conn, config, "r", now_fn=lambda: 160)
                    drive.assert_called_once()
                self.assertEqual(store.load_run(conn, "r")["state"], "INIT")

    def test_surviving_process_group_retains_reservation(self):
        from contextlib import closing
        import subprocess
        import sys
        if not Path("/proc/self/stat").exists():
            self.skipTest("requires Linux procfs")
        # An isolated supervisor disappears without executing its finally.
        script = """
from omb_runner import capacity
from omb_runner.config import RunnerConfig
import os, subprocess, sys
capacity.available_mb = lambda: 20000
with capacity.admit(RunnerConfig(), 'job', 'worker', 'g') as slot:
    child = subprocess.Popen(slot.command([sys.executable, '-c',
        "import time;print('ready',flush=True);time.sleep(20)"]),
        start_new_session=True, stdout=subprocess.PIPE)
    assert child.stdout.readline().strip() == b'ready'
    print(child.pid,flush=True)
    os._exit(0)
"""
        with tempfile.TemporaryDirectory() as home, patch.dict(
            os.environ, HOME=home, OMB_VM_CAPACITY="1", PYTHONPATH=str(Path(capacity.__file__).parents[1])
        ):
            pid = int(subprocess.check_output([sys.executable, "-B", "-c", script], timeout=15))
            with closing(capacity.connect(Path(home) / ".local/state/omb-capacity")) as db:
                try:
                    with capacity.transaction(db):
                        capacity.select_ticket(db, RunnerConfig(), 20000, 1, False)
                    self.assertEqual(db.execute("SELECT count(*) FROM tickets WHERE active=1").fetchone()[0], 1)
                finally:
                    os.killpg(pid, 9)
                for _ in range(100):
                    with capacity.transaction(db):
                        capacity.select_ticket(db, RunnerConfig(), 20000, 2, False)
                    if not db.execute("SELECT count(*) FROM tickets").fetchone()[0]:
                        break
                    capacity.time.sleep(0.02)
                self.assertEqual(db.execute("SELECT count(*) FROM tickets").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM cli_groups").fetchone()[0], 0)

    def test_policy_commands_cannot_reenter_the_production_pool(self):
        from omb_runner import integrations
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, OMB_VM_CAPACITY="1"):
            code, timed_out = integrations.run_verification_command(
                'test -z "$OMB_VM_CAPACITY"', repo_root=home, log_path=Path(home) / "out",
                env_overrides={"OMB_VM_CAPACITY": "1"},
            )
            self.assertEqual((code, timed_out), (0, False))
            self.assertEqual(os.environ["OMB_VM_CAPACITY"], "1")

    def test_changed_candidate_retains_completed_finder_after_timeout(self):
        from contextlib import closing
        from omb_runner import store, state_machine
        with tempfile.TemporaryDirectory() as home, closing(store.connect(Path(home) / "run.db")) as db:
            config = RunnerConfig(state_dir=Path(home))
            sha = "a"*40
            issue = "SHOULD_FIX: src/a.py:3 | evidence must survive"
            proof = dict(checked_sha=sha, verdict="fail", findings=[issue], evidence=["src/a.py:3"])
            ctx = dict(merge_candidate={"candidate_sha": sha},
                       verification_specs=[{"strategy": "code-review-deep", "role": "code-reviewer"}],
                       verifier_substeps={"code-reviewer": {"finders": {"finder1": proof}}})
            store.create_run(db, run_id="r", plan_id="p", task_id="t", repo_root=home,
                             base_sha=sha, context=ctx)
            for state in ["PLAN_VALIDATED", "MODEL_SELECTED", "VERIFYING"]:
                store.commit_step(db, "r", next_state=state, reason="fixture", context=ctx)
            with patch.object(capacity.Ticket, "expired", True), \
                    patch.object(state_machine, "_check_merge_checkout", return_value=False):
                result = state_machine.drive(db, config, "r")
            self.assertEqual(result["state"], "BLOCKED")
            entry = result["verification_results"]["code-reviewer"]
            self.assertIn(issue, entry["findings"])
            self.assertIn(issue, Path(entry["evidence"][0]).read_text())

    def test_worker_checks_lease_before_wait_and_again_before_spawn(self):
        from contextlib import closing
        from omb_runner import store
        from omb_runner.adapters import CliRequest
        with tempfile.TemporaryDirectory() as home, closing(store.connect(Path(home) / "run.db")) as db:
            config = RunnerConfig(state_dir=Path(home), opencode_bin="/bin/false")
            for name in ("r", "other"):
                store.create_run(db, run_id=name, plan_id="p", task_id="t", repo_root=home,
                                 base_sha="a"*40, context={}, authorized=True)
            for state in ["PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"]:
                store.commit_step(db, "r", next_state=state, reason="fixture", context={})
            self.assertTrue(store.claim_waiting_run(db, store.load_run(db, "r"), pid=os.getpid(), now=0))
            keys = ["write:path"]
            def acquire(name, now):
                return store.acquire_leases(db, run_id=name, owner_step="EXECUTING",
                                            resource_keys=keys, now=now)[0]
            self.assertTrue(acquire("r", 0))
            times = iter([0, 1200])
            def renew(duration):
                now = next(times)
                if now:
                    self.assertFalse(acquire("other", 1801))
                    store.release_run_leases(db, "r")
                    self.assertTrue(acquire("other", now))
                return store.renew_run_leases(db, "r", keys, now=now, ttl_sec=duration, pid=os.getpid())
            request = CliRequest(run_id="r", step_name="exec", repo_root=home, executor="opencode",
                                 model="example/model", effort=None, prompt="test", renew_leases=renew)
            with patch("subprocess.Popen") as launch:
                result = cli_runner.run_cli(request, config)
            launch.assert_not_called()
            self.assertEqual(result.error_detail, "resource_lease_lost")

    def test_vm_slot_visible_to_host_idle_monitor(self):
        import fcntl
        from omb_runner import state_machine
        with tempfile.TemporaryDirectory() as home, patch.object(Path, "home", return_value=Path(home)), \
                patch.dict(os.environ, OMB_VM_CAPACITY="1"):
            host = Path(home) / "Developer/agent_machinery/runner/state"
            host.mkdir(parents=True)
            config = RunnerConfig(state_dir=Path(home) / "private")
            with state_machine._acquire_run_slot_lock(config):
                with (host / "locks/run-slot-0.lock").open("r+") as probe:
                    with self.assertRaises(BlockingIOError):
                        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertFalse((host / "runner.sqlite3").exists())

    def test_concurrent_claim_wins_against_expired_waiter(self):
        from contextlib import closing
        from omb_runner import store, state_machine
        with tempfile.TemporaryDirectory() as home, closing(store.connect(Path(home) / "run.db")) as db:
            cfg = RunnerConfig(state_dir=Path(home))
            ctx = {"merge_candidate": {"candidate_sha": "a"*40}}
            store.create_run(db, run_id="r", plan_id="p", task_id="t", repo_root=home,
                             base_sha="a"*40, context=ctx)
            def claim(*args):
                store.claim_run_owner(db, "r", pid=os.getpid())
                store.acquire_leases(db, run_id="r", owner_step="VERIFYING", resource_keys=["res:gpu"])
                return True
            with patch.object(capacity.Ticket, "expired", True), \
                    patch.object(state_machine, "_check_merge_checkout", side_effect=claim):
                result = state_machine.drive(db, cfg, "r")
            self.assertEqual(result["state"], "INIT")
            self.assertEqual(store.load_run(db, "r")["owner_pid"], os.getpid())
            self.assertEqual(db.execute("SELECT count(*) FROM resource_leases").fetchone()[0], 1)

    def test_verifier_rechecks_leases_in_nested_threads_and_before_launch(self):
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import closing
        from omb_runner import store, state_machine
        from omb_runner.adapters import CliRequest
        with tempfile.TemporaryDirectory() as home, closing(store.connect(Path(home) / "run.db")) as db:
            cfg = RunnerConfig(state_dir=Path(home), opencode_bin="/bin/false")
            store.create_run(db, run_id="r", plan_id="p", task_id="t", repo_root=home,
                             base_sha="a"*40, context={}, authorized=True)
            for state in ["PLAN_VALIDATED", "MODEL_SELECTED", "VERIFYING"]:
                run = store.commit_step(db, "r", next_state=state, reason="fixture", context={})
            self.assertTrue(store.claim_waiting_run(db, run, pid=os.getpid(), now=0))
            run = store.load_run(db, "r")
            keys = ["res:gpu"]
            store.acquire_leases(db, run_id="r", owner_step="verify:test", resource_keys=keys, now=0)
            with patch.dict(os.environ, OMB_VM_CAPACITY="1"):
                cfg = state_machine._guard_verifier_leases(db, cfg, run, keys, lambda: 1790)
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.assertTrue(pool.submit(cfg.verifier_lease_guard, 1800).result())
            self.assertGreater(db.execute("SELECT expires_at FROM resource_leases").fetchone()[0], 1810)
            req = CliRequest(run_id="r", step_name="verify:test", repo_root=home, executor="opencode",
                             model="example/model", effort=None, prompt="test", result_kind="verifier")
            def release(*args):
                store.release_run_leases(db, "r")
                return 1
            with patch.object(cli_runner, "_host_memory_pressure_level", side_effect=release), \
                    patch("subprocess.Popen") as launch:
                result = cli_runner.run_cli(req, cfg)
            launch.assert_not_called()
            self.assertEqual(result.error_detail, "resource_lease_lost")

    def test_host_flock_uses_remaining_pool_deadline_then_releases_reservation(self):
        import fcntl
        from contextlib import ExitStack, closing
        from omb_runner import state_machine, store
        for limit in (1, 2):
            with self.subTest(limit=limit), ExitStack() as stack:
                home = Path(stack.enter_context(tempfile.TemporaryDirectory()))
                stack.enter_context(patch.object(Path, "home", return_value=home))
                stack.enter_context(patch.dict(os.environ, OMB_VM_CAPACITY="1"))
                stack.enter_context(patch.object(capacity, "owner", return_value="boot"))
                stack.enter_context(patch.object(capacity, "available_mb", return_value=20000))
                host = home / "Developer/agent_machinery/runner/state/locks"
                host.mkdir(parents=True)
                config = RunnerConfig(state_dir=home / "private", max_concurrent_runs=limit)
                for i in range(limit):
                    lock = state_machine._open_run_slot_lock(host, i)
                    stack.callback(os.close, lock)
                    fcntl.flock(lock, fcntl.LOCK_EX)
                db = stack.enter_context(closing(store.connect(home / "run.db")))
                store.create_run(db, run_id="r", plan_id="p", task_id="t", repo_root=str(home),
                                 base_sha="a"*40, context={"task_snapshot": {}})
                with patch.object(capacity.time, "monotonic", side_effect=[0, 1799.99, 1800]), \
                        patch.object(capacity.time, "sleep") as sleep:
                    result = state_machine.drive(db, config, "r", now_fn=lambda: 100)
                self.assertEqual(result["state"], "PAUSED_QUOTA")
                self.assertEqual(result["resume_after"], 160)
                self.assertAlmostEqual(sleep.call_args.args[0], 0.01)
                pool = stack.enter_context(closing(capacity.connect(home / ".local/state/omb-capacity")))
                self.assertEqual(pool.execute("SELECT count(*) FROM tickets").fetchone()[0], 0)

    def test_serial_quota_flock_also_expires(self):
        import fcntl
        from omb_runner.adapters import CliRequest
        with tempfile.TemporaryDirectory() as home, patch.object(Path, "home", return_value=Path(home)), \
                patch.dict(os.environ, OMB_VM_CAPACITY="1"), \
                patch.object(capacity, "owner", return_value="boot"), \
                patch.object(capacity, "available_mb", return_value=20000):
            root = Path(home)
            cfg = RunnerConfig(state_dir=root, opencode_bin="/bin/false")
            req = CliRequest(run_id="r", step_name="exec", repo_root=home, executor="opencode",
                             model="example/model", effort=None, prompt="test", quota_group="opengateway")
            (root / "locks").mkdir()
            with (root / "locks/qg-opengateway.lock").open("a") as lock, \
                    patch.object(capacity.time, "monotonic", side_effect=[0, 1800]), \
                    patch("subprocess.Popen") as launch:
                fcntl.flock(lock, fcntl.LOCK_EX)
                res = cli_runner.run_cli(req, cfg)
            self.assertEqual(res.error_detail, "vm_capacity_timeout")
            launch.assert_not_called()

    def test_nonreading_cli_cannot_stall_large_prompt_past_timeout(self):
        from omb_runner.adapters import CliRequest
        with tempfile.TemporaryDirectory() as home:
            root = Path(home)
            exe = root / "mock-codex"
            exe.write_text("#!/usr/bin/env python3\nimport time\ntime.sleep(5)\n")
            exe.chmod(0o700)
            cfg = RunnerConfig(state_dir=root, codex_bin=str(exe))
            req = CliRequest(run_id="r", step_name="exec", repo_root=home, executor="codex",
                             model="example", effort="high", prompt="a"*(2**20), timeout_sec=1)
            result = cli_runner.run_cli(req, cfg)
            self.assertEqual(result.status, "timed_out")
            self.assertEqual(result.error_detail, "cli_timeout_expired")

    def test_live_vm_waiter_survives_recovery_and_releases_on_error(self):
        from contextlib import closing, contextmanager
        from omb_runner import lifecycle, state_machine, store
        with tempfile.TemporaryDirectory() as home, closing(store.connect(Path(home) / "run.db")) as db, \
                patch.dict(os.environ, OMB_VM_CAPACITY="1"):
            cfg = RunnerConfig(state_dir=Path(home))
            old = store.create_run(db, run_id="r", plan_id="p", task_id="t", repo_root=home,
                                   base_sha="a"*40, context={}, now=0)

            @contextmanager
            def waiting(*args, **kwargs):
                run = store.load_run(db, "r")
                self.assertEqual(run["owner_pid"], os.getpid())
                self.assertFalse(store.is_run_stalled(run, now=301))
                self.assertFalse(store.claim_waiting_run(db, run, pid=os.getpid(), now=301))
                for stale in ([], [old]):
                    with patch.object(lifecycle, "find_stalled_runs", return_value=stale):
                        answer = lifecycle.recover_stalled_runs(db, cfg, now=301)
                    self.assertEqual(answer["recovered_count"], 0)
                self.assertEqual(store.load_run(db, "r")["state"], "INIT")
                raise RuntimeError("interrupted wait")
                yield
            with patch.object(capacity, "admit", waiting), self.assertRaisesRegex(RuntimeError, "interrupted wait"):
                state_machine.drive(db, cfg, "r", now_fn=lambda: 0)
            self.assertIsNone(store.load_run(db, "r")["owner_pid"])

    def test_resume_keeps_lease_through_admission_and_candidate_recheck(self):
        from contextlib import closing, contextmanager
        from omb_runner import state_machine, store
        with tempfile.TemporaryDirectory() as home, closing(store.connect(Path(home) / "run.db")) as db, \
                patch.dict(os.environ, OMB_VM_CAPACITY="1"), patch.object(Path, "home", return_value=Path(home)):
            cfg = RunnerConfig(state_dir=Path(home) / "state")
            task = dict(write_paths=["src.py"], resources=["device"])
            keys = store.build_resource_keys(home, task["write_paths"], task["resources"])
            ctx = dict(task_snapshot=task, paused_from_state="EXECUTING")
            store.create_run(db, run_id="r", plan_id="p", task_id="t", repo_root=home,
                             base_sha="a"*40, context=ctx, now=0, authorized=True)
            for state in ["PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "PAUSED_QUOTA"]:
                store.commit_step(db, "r", next_state=state, reason="fixture", context=ctx, now=0)
            clock = [10]

            @contextmanager
            def queue(*args, **kwargs):
                clock[0] += 1799
                yield capacity.Ticket()

            def execute(conn, config, run, now_fn):
                clock[0] += 2
                self.assertTrue(store.renew_run_leases(
                    conn, "r", keys, now=now_fn(), ttl_sec=1800, pid=os.getpid()))
                store.commit_step(conn, "r", next_state="GATING", reason="checked",
                                  context=run["context"], now=now_fn())

            def done(conn, config, run, now_fn):
                store.commit_step(conn, "r", next_state="DONE", reason="checked",
                                  context=run["context"], now=now_fn())

            with patch.object(capacity, "admit", queue), \
                    patch.dict(state_machine.HANDLERS, EXECUTING=execute, GATING=done):
                result = state_machine.resume_run(db, cfg, "r", now_fn=lambda: clock[0])
            self.assertEqual(result["state"], "DONE")
            self.assertEqual(db.execute("SELECT count(*) FROM resource_leases").fetchone()[0], 0)

    def test_quota_checkpoint_accepts_partial_work_but_rejects_later_edits(self):
        from contextlib import closing
        import subprocess
        from omb_runner import state_machine, store
        with tempfile.TemporaryDirectory() as home, closing(store.connect(Path(home) / "run.db")) as db:
            root = Path(home) / "repo"
            root.mkdir()
            def git(*args):
                return subprocess.check_output(["git", "-c", "user.name=Fixture",
                    "-c", "user.email=test@example.invalid", *args], cwd=root, text=True).strip()
            git("init", "-q")
            git("commit", "-qm", "base", "--allow-empty")
            base = git("rev-parse", "HEAD")
            cfg = RunnerConfig(state_dir=Path(home) / "state")
            path = root / "a"
            path.write_text("new commit")
            git("add", "a")
            git("commit", "-qm", "partial")
            path.write_text("index")
            git("add", "a")
            path.write_text("worktree")
            extra = root / "new"
            extra.write_text("untracked")
            candidates = [{"id": "worker", "executor": "codex", "model": "fixture",
                           "environment": "local", "quota_group": "fixture"}]
            ctx = {"task_snapshot": {"write_paths": ["a"], "resources": [], "goal": "test",
                                     "verification": [], "acceptance": ["ok"]},
                   "selector_input": {}, "catalog_path": "fixture", "candidates": candidates}
            run = store.create_run(db, run_id="r", plan_id="p", task_id="t", repo_root=str(root),
                                   base_sha=base, context=ctx, authorized=True)
            with patch.dict(os.environ, OMB_VM_CAPACITY="1"):
                state_machine._checkpoint_worker(run, ctx)
            self.assertNotEqual(ctx["coding_checkpoint"]["head"], base)
            for state in ["PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "PAUSED_QUOTA"]:
                store.commit_step(db, "r", next_state=state, reason="fixture", context=ctx)
            with patch.object(state_machine, "drive") as drive:
                for file in (path, extra):
                    saved = file.read_text()
                    file.write_text("later edits")
                    with self.assertRaises(state_machine.RunnerError):
                        state_machine.resume_run(db, cfg, "r")
                    file.write_text(saved)
                drive.assert_not_called()
                state_machine.resume_run(db, cfg, "r")
                drive.assert_called_once()
            self.assertEqual(store.load_run(db, "r")["state"], "EXECUTING")
            self.assertTrue(store.claim_waiting_run(db, store.load_run(db, "r"), pid=os.getpid(), now=0))

            # A failed admission must not consume the saved checkpoint before a retry.
            from contextlib import nullcontext
            import time
            with patch.dict(os.environ, OMB_VM_CAPACITY="1"), \
                    patch.object(state_machine.integrations, "check_candidates",
                                 return_value=(0, {"candidates": candidates}, "")), \
                    patch.object(capacity, "admit", return_value=nullcontext(SimpleNamespace(expired=True))) as admit, \
                    patch.object(cli_runner, "_run_admitted_cli") as launch:
                retry = state_machine._handle_executing(db, cfg, store.load_run(db, "r"), time.time)
                self.assertEqual(retry["state"], "EXECUTING")
                self.assertEqual(retry["context"]["transient_retries"], {"worker": 1})
                path.write_text("changed between attempts")
                result = state_machine._handle_executing(db, cfg, store.load_run(db, "r"), time.time)
                self.assertEqual(result["state"], "BLOCKED")
                admit.assert_called_once()
                launch.assert_not_called()
