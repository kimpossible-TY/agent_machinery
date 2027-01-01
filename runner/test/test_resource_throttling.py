"""Regression tests for global run-slot flock throttling, verifier parallelism cap, and subprocess nice priority."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

from omb_runner import cli_runner, state_machine, store, verifiers
from omb_runner.adapters.base import CliRequest, CliResult
from omb_runner.config import RunnerConfig


def _write_py_exec(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable} -B\n{body}", encoding="utf-8")
    path.chmod(0o755)
    return str(path)


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs" / "guide.md").write_text("# Guide\n\nOverview.\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=repo, check=True)
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()


def _create_egm_plugin(root: Path) -> Path:
    agents = root / "agents"
    stds = root / "resources" / "document_standards"
    agents.mkdir(parents=True, exist_ok=True)
    stds.mkdir(parents=True, exist_ok=True)
    for name in ("comprehension.md", "codebase_details.md", "style.md", "synthesizer.md"):
        (agents / name).write_text(f"# Persona {name}\n", encoding="utf-8")
    (stds / "implementation-readiness-standard.md").write_text("# Standard\n", encoding="utf-8")
    return root


def _advance_run_to(conn, run_id: str, states: list[str], *, current_sha: str | None = None, now: int = 1000) -> dict:
    run = store.load_run(conn, run_id)
    for st in states:
        run = store.commit_step(
            conn,
            run_id,
            next_state=st,
            reason="test_fixture",
            context=run["context"],
            current_sha=current_sha if current_sha is not None else run["current_sha"],
            now=now,
        )
    return run


def _make_run_context(repo_root: Path, *, specs: list[dict] | None = None) -> dict:
    cand = {
        "id": "agy-neon-high",
        "executor": "agy",
        "model": "gemini-4-neon-high",
        "effort": "high",
        "environment": "local",
        "quota_group": "google-primary",
    }
    return {
        "schema_version": 1,
        "canonical_repo_root": str(repo_root),
        "task_snapshot": {
            "task_id": "t1",
            "goal": "Test goal",
            "acceptance": ["ok"],
            "write_paths": ["src/app.py"],
            "read_paths": [],
            "resources": [],
            "verification": ["true"],
        },
        "selector_input": {
            "task_id": "t1",
            "goal": "Test goal",
            "acceptance": ["ok"],
            "required_tools": ["repository", "shell"],
        },
        "candidates": [cand],
        "active_candidate_idx": 0,
        "blocked_quota_groups": [],
        "disabled_profiles": [],
        "quota_resets": [],
        "resume_sessions": {},
        "verification_specs": specs or [],
        "verification_roles": [s["role"] for s in (specs or [])],
        "verification_results": {},
        "verifier_substeps": {},
    }


def _verifier_cli_ok(role: str, checked_sha: str | None = None) -> CliResult:
    return CliResult(
        status="ok",
        exit_code=0,
        session_id=f"ses-{role}",
        structured_output={
            "role": role,
            "verdict": "pass",
            "findings": [],
            "checked_sha": checked_sha,
            "evidence": [f"checked:{role}"],
            "unverified_items": [],
            "next_action": None,
        },
        stdout_log_path="",
        stderr_log_path="",
        error_detail=None,
        retry_after_sec=None,
    )


class ResourceThrottlingConfigTests(IsolatedRunnerTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_defaults_and_valid_env_parsing(self):
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("OMB_MAX_CONCURRENT_RUNS", "OMB_MAX_PARALLEL_VERIFIERS", "OMB_SUBPROCESS_NICE")
        }
        with patch.dict(os.environ, {**clean_env, "OMB_IGNORE_HOST_ENV": "1"}, clear=True):
            cfg = RunnerConfig.from_env(state_dir=self.root / "state")
            self.assertEqual(cfg.max_concurrent_runs, 1)
            self.assertEqual(cfg.max_parallel_verifiers, 1)
            self.assertEqual(cfg.subprocess_nice, 10)

        with patch.dict(
            os.environ,
            {
                "OMB_MAX_CONCURRENT_RUNS": "  ",
                "OMB_MAX_PARALLEL_VERIFIERS": "",
                "OMB_SUBPROCESS_NICE": "   ",
            },
        ):
            cfg_ws = RunnerConfig.from_env(state_dir=self.root / "state")
            self.assertEqual(cfg_ws.max_concurrent_runs, 1)
            self.assertEqual(cfg_ws.max_parallel_verifiers, 1)
            self.assertEqual(cfg_ws.subprocess_nice, 10)

        with patch.dict(
            os.environ,
            {
                "OMB_MAX_CONCURRENT_RUNS": "3",
                "OMB_MAX_PARALLEL_VERIFIERS": "2",
                "OMB_SUBPROCESS_NICE": "0",
            },
        ):
            cfg_custom = RunnerConfig.from_env(state_dir=self.root / "state")
            self.assertEqual(cfg_custom.max_concurrent_runs, 3)
            self.assertEqual(cfg_custom.max_parallel_verifiers, 2)
            self.assertEqual(cfg_custom.subprocess_nice, 0)

        with patch.dict(os.environ, {"OMB_SUBPROCESS_NICE": " 20 "}):
            cfg_max_nice = RunnerConfig.from_env(state_dir=self.root / "state")
            self.assertEqual(cfg_max_nice.subprocess_nice, 20)

    def test_invalid_and_out_of_range_env_values_raise_value_error(self):
        for bad in ("0", "-1", "abc", "1.5"):
            with self.subTest(env="OMB_MAX_CONCURRENT_RUNS", value=bad):
                with patch.dict(os.environ, {"OMB_MAX_CONCURRENT_RUNS": bad}):
                    with self.assertRaises(ValueError):
                        RunnerConfig.from_env(state_dir=self.root / "state")

        for bad in ("0", "-3", "many", "2.0"):
            with self.subTest(env="OMB_MAX_PARALLEL_VERIFIERS", value=bad):
                with patch.dict(os.environ, {"OMB_MAX_PARALLEL_VERIFIERS": bad}):
                    with self.assertRaises(ValueError):
                        RunnerConfig.from_env(state_dir=self.root / "state")

        for bad in ("-1", "21", "100", "low", "10.5"):
            with self.subTest(env="OMB_SUBPROCESS_NICE", value=bad):
                with patch.dict(os.environ, {"OMB_SUBPROCESS_NICE": bad}):
                    with self.assertRaises(ValueError):
                        RunnerConfig.from_env(state_dir=self.root / "state")

        # Direct dataclass construction also enforces invariants.
        with self.assertRaises(ValueError):
            RunnerConfig(state_dir=self.root / "state", max_concurrent_runs=0)
        with self.assertRaises(ValueError):
            RunnerConfig(state_dir=self.root / "state", max_parallel_verifiers=0)
        with self.assertRaises(ValueError):
            RunnerConfig(state_dir=self.root / "state", subprocess_nice=-1)
        with self.assertRaises(ValueError):
            RunnerConfig(state_dir=self.root / "state", subprocess_nice=21)
        with self.assertRaises(ValueError):
            RunnerConfig(state_dir=self.root / "state", max_concurrent_runs=True)  # type: ignore[arg-type]


class GlobalRunSlotThrottlingTests(IsolatedRunnerTestCase):
    def test_custom_vm_root_controls_admission_even_with_private_state(self):
        cfg = RunnerConfig(state_dir=self.state_dir, runner_root=self.root / "installed")
        no_persisted = self.root / "no-machinery-root"
        with patch.object(Path, "is_file", return_value=True), \
                patch.object(state_machine, "_VM_MACHINERY_ROOT_FILE", no_persisted), \
                patch.dict(os.environ, OMB_REMOTE_MACHINERY_ROOT="/srv/fixture-root"):
            self.assertEqual(state_machine._vm_state_dir(cfg), Path("/srv/fixture-root/runner/state"))
            del os.environ["OMB_REMOTE_MACHINERY_ROOT"]
            # Installed autostop watches the home-default machinery state,
            # never an alternate/test checkout's runner/state.
            import pwd as _pwd
            expected = Path(_pwd.getpwuid(os.getuid()).pw_dir) / "Developer/agent_machinery/runner/state"
            self.assertEqual(state_machine._vm_state_dir(cfg), expected)

    def test_vm_state_dir_gated_and_unmapped_uid_safe(self):
        cfg = RunnerConfig(state_dir=self.state_dir, runner_root=self.root / "installed")
        no_persisted = self.root / "no-machinery-root"
        boot_only = lambda self: str(self).endswith("boot_id")  # noqa: E731
        with patch.object(Path, "is_file", boot_only), \
                patch.object(state_machine, "_VM_MACHINERY_ROOT_FILE", no_persisted), \
                patch.dict(os.environ, {}, clear=True):
            # Ordinary Linux host (no autostop installed, no env): no escape.
            self.assertIsNone(state_machine._vm_state_dir(cfg))
        with patch.object(Path, "is_file", return_value=True), \
                patch.object(state_machine, "_VM_MACHINERY_ROOT_FILE", no_persisted), \
                patch.dict(os.environ, {}, clear=True), \
                patch.object(state_machine.pwd, "getpwuid", side_effect=KeyError("unmapped")):
            self.assertIsNone(state_machine._vm_state_dir(cfg))

    def test_persisted_machinery_root_file_controls_vm_fence(self):
        cfg = RunnerConfig(state_dir=self.state_dir, runner_root=self.root / "installed")
        persisted = self.root / "machinery-root"
        persisted.write_text("/srv/custom-root\n")
        with patch.object(Path, "is_file", return_value=True), \
                patch.dict(os.environ, {}, clear=True), \
                patch.object(state_machine, "_VM_MACHINERY_ROOT_FILE", persisted):
            self.assertEqual(state_machine._vm_state_dir(cfg),
                             Path("/srv/custom-root/runner/state"))
            for invalid in ("relative/path", "/srv/invalid root"):
                persisted.write_text(invalid + "\n")
                with self.assertRaisesRegex(state_machine.RunnerError, "invalid_vm_machinery_root"):
                    state_machine._vm_state_dir(cfg)
        # Symlinked persisted file must be refused (never silently fall back).
        sym_persisted = self.root / "machinery-root-link"
        persisted.write_text("/srv/custom-root\n")
        sym_persisted.symlink_to(persisted)
        with patch.object(Path, "is_file", return_value=True), \
                patch.dict(os.environ, {}, clear=True), \
                patch.object(state_machine, "_VM_MACHINERY_ROOT_FILE", sym_persisted):
            with self.assertRaisesRegex(state_machine.RunnerError, "invalid_vm_machinery_root"):
                state_machine._vm_state_dir(cfg)
        # Non-regular persisted roots (directory/FIFO) and unreadable
        # persisted files must fail closed, never silently fall back to
        # the home-default fence detached from vm-idle-autostop.
        dir_persisted = self.root / "machinery-root-dir"
        dir_persisted.mkdir()
        with patch.object(Path, "is_file", return_value=True), \
                patch.dict(os.environ, {}, clear=True), \
                patch.object(state_machine, "_VM_MACHINERY_ROOT_FILE", dir_persisted):
            with self.assertRaisesRegex(state_machine.RunnerError, "invalid_vm_machinery_root"):
                state_machine._vm_state_dir(cfg)
        if hasattr(os, "mkfifo"):
            fifo_persisted = self.root / "machinery-root-fifo"
            os.mkfifo(fifo_persisted)
            with patch.object(Path, "is_file", return_value=True), \
                    patch.dict(os.environ, {}, clear=True), \
                    patch.object(state_machine, "_VM_MACHINERY_ROOT_FILE", fifo_persisted):
                with self.assertRaisesRegex(state_machine.RunnerError, "invalid_vm_machinery_root"):
                    state_machine._vm_state_dir(cfg)
        persisted.write_text(f"{self.root}/custom-root\n")
        _real_open = os.open
        def _denied_open(path, flags, *a, **kw):
            if Path(path) == persisted:
                raise PermissionError("denied")
            return _real_open(path, flags, *a, **kw)
        with patch.object(Path, "is_file", return_value=True), \
                patch.dict(os.environ, {}, clear=True), \
                patch.object(state_machine, "_VM_MACHINERY_ROOT_FILE", persisted), \
                patch.object(state_machine.os, "open", side_effect=_denied_open):
            with self.assertRaisesRegex(state_machine.RunnerError, "invalid_vm_machinery_root"):
                state_machine._vm_state_dir(cfg)
        # IsolatedRunnerTestCase shields _vm_state_dir from host /etc/omb-runner/machinery-root
        # and /usr/local/sbin/omb-idle-autostop by default.
        self.assertIsNone(state_machine._vm_state_dir(cfg))
        # A stale persisted file without the installed autostop binary must
        # not escape the ordinary-host gate.
        persisted.write_text("/srv/stale-root\n")
        only_boot_and_persisted = lambda p: str(p) in (
            "/proc/sys/kernel/random/boot_id", str(persisted))  # noqa: E731
        with patch.object(Path, "is_file", only_boot_and_persisted), \
                patch.dict(os.environ, {}, clear=True), \
                patch.object(state_machine, "_VM_MACHINERY_ROOT_FILE", persisted):
            self.assertIsNone(state_machine._vm_state_dir(cfg))

    def test_setup_timers_propagate_and_persist_machinery_root(self):
        script = (Path(__file__).resolve().parents[1] / "scripts" / "setup-agent-vm.sh").read_text(
            encoding="utf-8")
        self.assertIn('getent passwd "${USER}"', script)
        self.assertIn("Environment=OMB_REMOTE_MACHINERY_ROOT=${machinery_root}", script)
        self.assertIn("/etc/omb-runner/machinery-root", script)
        self.assertIn("--state-dir ${machinery_root}/runner/state", script)

    def test_locks_dir_helper_is_single_shared_owner(self):
        from omb_runner import cli_runner as _cli_runner
        from omb_runner.state_locks import ensure_locks_dir
        self.assertIs(state_machine.ensure_locks_dir, ensure_locks_dir)
        self.assertIs(_cli_runner.ensure_locks_dir, ensure_locks_dir)
        # The quota-queue path goes through the same helper: a symlinked
        # locks dir is refused before any lock file is created inside it.
        target = self.root / "elsewhere2"
        target.mkdir()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "locks").symlink_to(target, target_is_directory=True)
        from dataclasses import replace
        cfg = RunnerConfig(state_dir=self.state_dir)
        quota_cfg = replace(cfg, serialized_quota_groups=("g1",))
        with self.assertRaises(OSError):
            with _cli_runner._quota_group_queue_lock(quota_cfg, "g1"):
                self.fail("entered quota lock on symlinked locks dir")
        self.assertEqual(list(target.iterdir()), [])

    def test_ensure_locks_dir_creates_fresh_state_and_locks_privately_under_umask_022(self):
        from omb_runner.state_locks import ensure_locks_dir
        fresh = self.root / "fresh-mode"
        fresh.mkdir()
        state = fresh / "state"
        old_umask = os.umask(0o022)
        try:
            locks = ensure_locks_dir(state)
            observed_umask = os.umask(0o022)
        finally:
            os.umask(old_umask)
        self.assertEqual(observed_umask, 0o022)
        self.assertEqual(locks, state / "locks")
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(locks.stat().st_mode), 0o700)

    def test_ensure_locks_dir_preserves_existing_modes_and_refuses_symlink_state(self):
        from omb_runner.state_locks import ensure_locks_dir
        state = self.root / "existing-mode-state"
        state.mkdir()
        os.chmod(state, 0o755)
        old_umask = os.umask(0o022)
        try:
            locks = ensure_locks_dir(state)
        finally:
            os.umask(old_umask)
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(locks.stat().st_mode), 0o700)
        os.chmod(locks, 0o755)
        old_umask = os.umask(0o022)
        try:
            self.assertEqual(ensure_locks_dir(state), locks)
        finally:
            os.umask(old_umask)
        self.assertEqual(stat.S_IMODE(state.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(locks.stat().st_mode), 0o755)

        target = self.root / "symlink-state-target"
        target.mkdir()
        link_state = self.root / "symlink-state"
        link_state.symlink_to(target, target_is_directory=True)
        with self.assertRaises(OSError):
            ensure_locks_dir(link_state)
        self.assertEqual(list(target.iterdir()), [])

    def test_ensure_locks_dir_refuses_symlink_without_creating_inside(self):
        target = self.root / "elsewhere"
        target.mkdir()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / "locks").symlink_to(target, target_is_directory=True)
        with self.assertRaises(OSError):
            state_machine._ensure_locks_dir(self.state_dir)
        self.assertFalse((target / "admission.lock").exists())

    def test_publisher_and_custom_state_share_vm_shutdown_fence(self):
        vm = self.state_dir / "vm"
        with patch.object(state_machine, "_vm_state_dir", return_value=vm):
            for state in (vm / "github-merge-gate", self.state_dir / "other"):
                with state_machine._run_admission(RunnerConfig(state_dir=state)):
                    with (vm / "locks/admission.lock").open("r+b") as service:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(service, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with (vm / "locks/admission.lock").open("r+b") as service:
                fcntl.flock(service, fcntl.LOCK_EX | fcntl.LOCK_NB)
                service.write(b"boot\n")
            with (patch.object(Path, "is_file", return_value=True),
                  patch.object(Path, "read_bytes", return_value=b"boot\n"),
                  self.assertRaisesRegex(state_machine.RunnerError, "vm_shutdown_pending"),
                  state_machine._run_admission(RunnerConfig(state_dir=vm / "github-merge-gate"))):
                self.fail("admitted during shutdown")

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "state"
        self.db_path = self.state_dir / "runner.sqlite3"

    def _seed_active_run(self, conn, run_id: str) -> None:
        store.create_run(
            conn,
            run_id=run_id,
            plan_id="p-slot",
            task_id=run_id,
            repo_root=str(self.root),
            base_sha="a" * 40,
            context=_make_run_context(self.root),
            authorized=True,
            now=1000,
        )
        _advance_run_to(
            conn,
            run_id,
            ["PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "GATING"],
            current_sha="b" * 40,
            now=1000,
        )

    def test_default_max_concurrent_runs_1_serializes_concurrent_drive_calls(self):
        with closing(store.connect(self.db_path)) as conn:
            self._seed_active_run(conn, "run-1")
            self._seed_active_run(conn, "run-2")

        cfg = RunnerConfig(state_dir=self.state_dir, db_path=self.db_path)
        self.assertEqual(cfg.max_concurrent_runs, 1)

        mu = threading.Lock()
        active = 0
        max_active = 0
        events: list[tuple[str, str, float]] = []

        real_sleep = time.sleep

        def fake_gating(conn, config, run, now_fn):
            nonlocal active, max_active
            with mu:
                active += 1
                max_active = max(max_active, active)
                events.append(("START", run["run_id"], time.monotonic()))
            real_sleep(0.15)
            with mu:
                events.append(("END", run["run_id"], time.monotonic()))
                active -= 1
            return store.commit_step(
                conn,
                run["run_id"],
                next_state="DONE",
                reason="test_done",
                context=dict(run["context"]),
                now=int(now_fn()),
            )

        def worker(run_id: str) -> dict:
            with closing(store.connect(self.db_path)) as conn:
                return state_machine.drive(conn, cfg, run_id, now_fn=lambda: 1001)

        with patch.dict(state_machine.HANDLERS, {"GATING": fake_gating}), \
             patch.object(state_machine.time, "sleep") as mock_sm_sleep:
            with ThreadPoolExecutor(max_workers=2) as pool:
                s1, s2 = list(pool.map(worker, ("run-1", "run-2")))

        self.assertEqual(s1["state"], "DONE")
        self.assertEqual(s2["state"], "DONE")
        self.assertEqual(max_active, 1)
        self.assertEqual([e[0] for e in events], ["START", "END", "START", "END"])
        self.assertLessEqual(events[1][2], events[2][2])
        # max_concurrent_runs == 1 uses blocking LOCK_EX without busy-polling via sleep.
        mock_sm_sleep.assert_not_called()

        slot0 = self.state_dir / "locks" / "run-slot-0.lock"
        self.assertTrue(slot0.is_file())
        self.assertEqual(stat.S_IMODE(slot0.stat().st_mode), 0o600)
        self.assertFalse((self.state_dir / "locks" / "run-slot-1.lock").exists())

        # Slot lock must be released after drive() returns.
        fd = os.open(slot0, os.O_RDWR | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def test_max_concurrent_runs_2_allows_two_overlapping_and_queues_third(self):
        with closing(store.connect(self.db_path)) as conn:
            for rid in ("run-a", "run-b", "run-c"):
                self._seed_active_run(conn, rid)

        cfg = RunnerConfig(state_dir=self.state_dir, db_path=self.db_path, max_concurrent_runs=2)

        mu = threading.Lock()
        active = 0
        max_active = 0
        pair_barrier = threading.Barrier(2, timeout=5.0)
        barrier_used = 0

        def fake_gating(conn, config, run, now_fn):
            nonlocal active, max_active, barrier_used
            with mu:
                active += 1
                max_active = max(max_active, active)
                use_barrier = barrier_used < 2
                if use_barrier:
                    barrier_used += 1
            try:
                if use_barrier:
                    # Only passes if 2 concurrent drive() calls truly overlap!
                    pair_barrier.wait()
                time.sleep(0.08)
            finally:
                with mu:
                    active -= 1
            return store.commit_step(
                conn,
                run["run_id"],
                next_state="DONE",
                reason="test_done",
                context=dict(run["context"]),
                now=int(now_fn()),
            )

        def worker(run_id: str) -> dict:
            with closing(store.connect(self.db_path)) as conn:
                return state_machine.drive(conn, cfg, run_id, now_fn=lambda: 1001)

        with patch.dict(state_machine.HANDLERS, {"GATING": fake_gating}):
            with ThreadPoolExecutor(max_workers=3) as pool:
                summaries = list(pool.map(worker, ("run-a", "run-b", "run-c")))

        self.assertEqual([s["state"] for s in summaries], ["DONE", "DONE", "DONE"])
        self.assertEqual(max_active, 2)
        for idx in (0, 1):
            slot = self.state_dir / "locks" / f"run-slot-{idx}.lock"
            self.assertTrue(slot.is_file())
            self.assertEqual(stat.S_IMODE(slot.stat().st_mode), 0o600)
            fd = os.open(slot, os.O_RDWR | os.O_NOFOLLOW)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def test_slot_lock_released_when_handler_raises(self):
        with closing(store.connect(self.db_path)) as conn:
            self._seed_active_run(conn, "run-err")
            cfg = RunnerConfig(state_dir=self.state_dir, db_path=self.db_path)

            def boom(conn, config, run, now_fn):
                raise RuntimeError("simulated_handler_crash")

            with patch.dict(state_machine.HANDLERS, {"GATING": boom}):
                with self.assertRaisesRegex(RuntimeError, "simulated_handler_crash"):
                    state_machine.drive(conn, cfg, "run-err", now_fn=lambda: 1001)

        slot0 = self.state_dir / "locks" / "run-slot-0.lock"
        self.assertTrue(slot0.is_file())
        fd = os.open(slot0, os.O_RDWR | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def test_symlink_run_slot_lock_and_locks_dir_refused(self):
        with closing(store.connect(self.db_path)) as conn:
            self._seed_active_run(conn, "run-sym")
            cfg = RunnerConfig(state_dir=self.state_dir, db_path=self.db_path)

            locks_dir = self.state_dir / "locks"
            locks_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            decoy = self.root / "decoy.txt"
            decoy.write_text("untouched", encoding="utf-8")
            (locks_dir / "run-slot-0.lock").symlink_to(decoy)

            called = []
            with patch.dict(state_machine.HANDLERS, {"GATING": lambda *a, **kw: called.append(1)}):
                with self.assertRaises(OSError):
                    state_machine.drive(conn, cfg, "run-sym", now_fn=lambda: 1001)
            self.assertEqual(called, [])
            self.assertEqual(decoy.read_text(encoding="utf-8"), "untouched")

            # Also refuse symlink locks directory itself.
            (locks_dir / "run-slot-0.lock").unlink()
            (locks_dir / "admission.lock").unlink()
            locks_dir.rmdir()
            decoy_dir = self.root / "decoy-dir"
            decoy_dir.mkdir()
            locks_dir.symlink_to(decoy_dir)
            with patch.dict(state_machine.HANDLERS, {"GATING": lambda *a, **kw: called.append(1)}):
                with self.assertRaises(OSError):
                    state_machine.drive(conn, cfg, "run-sym", now_fn=lambda: 1001)
            self.assertEqual(called, [])

            # Quota-group queue lock also refuses the symlinked locks directory uniformly.
            with self.assertRaises(OSError):
                with cli_runner._quota_group_queue_lock(cfg, "aws-bedrock"):
                    pass

    def test_drive_returns_immediately_for_terminal_and_paused_runs_while_slot_held(self):
        with closing(store.connect(self.db_path)) as conn:
            self._seed_active_run(conn, "run-done")
            _advance_run_to(conn, "run-done", ["DONE"], current_sha="b" * 40, now=1001)

            store.create_run(
                conn,
                run_id="run-paused",
                plan_id="p-slot",
                task_id="t-paused",
                repo_root=str(self.root),
                base_sha="a" * 40,
                context=_make_run_context(self.root),
                authorized=False,
                now=1000,
            )
            _advance_run_to(conn, "run-paused", ["PLAN_VALIDATED", "PAUSED_APPROVAL"], now=1001)

            locks_dir = self.state_dir / "locks"
            locks_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            slot0 = locks_dir / "run-slot-0.lock"
            held_fd = os.open(slot0, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            try:
                fcntl.flock(held_fd, fcntl.LOCK_EX)
                cfg = RunnerConfig(state_dir=self.state_dir, db_path=self.db_path, max_concurrent_runs=1)

                # An elapsed-time assertion after drive cannot interrupt a blocking flock.
                with patch.object(state_machine, "_acquire_run_slot_lock",
                                  side_effect=AssertionError("unexpected run slot request")) as acquire:
                    done_summary = state_machine.drive(conn, cfg, "run-done", now_fn=lambda: 1002)
                    paused_summary = state_machine.drive(conn, cfg, "run-paused", now_fn=lambda: 1002)
                acquire.assert_not_called()

                self.assertEqual(done_summary["state"], "DONE")
                self.assertEqual(paused_summary["state"], "PAUSED_APPROVAL")
            finally:
                fcntl.flock(held_fd, fcntl.LOCK_UN)
                os.close(held_fd)


class InternalVerifierParallelismCapTests(IsolatedRunnerTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        self.head_sha = _init_git_repo(self.repo)
        self.state_dir = self.root / "state"
        self.db_path = self.state_dir / "runner.sqlite3"

    def _seed_verifying_run(self, conn, run_id: str, specs: list[dict]) -> dict:
        context = _make_run_context(self.repo, specs=specs)
        # These tests step the verifier dispatch once to observe concurrency.
        context["task_snapshot"]["verification"] = []
        store.create_run(
            conn,
            run_id=run_id,
            plan_id="p-ver",
            task_id="t1",
            repo_root=str(self.repo),
            base_sha=self.head_sha,
            context=context,
            authorized=True,
            now=1000,
        )
        return _advance_run_to(
            conn,
            run_id,
            ["PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING", "VERIFYING"],
            current_sha=self.head_sha,
            now=1000,
        )

    def test_standard_readonly_verifiers_serialized_by_default_and_parallel_when_opted_in(self):
        specs = verifiers.normalize_verification_specs(["code-reviewer", "code-tester", "docs-auditor"])
        with closing(store.connect(self.db_path)) as conn:
            # 1. Default max_parallel_verifiers=1 -> strictly sequential, no overlap.
            run_seq = self._seed_verifying_run(conn, "run-std-seq", specs)
            cfg_seq = RunnerConfig(state_dir=self.state_dir, db_path=self.db_path)
            self.assertEqual(cfg_seq.max_parallel_verifiers, 1)

            mu = threading.Lock()
            active = 0
            max_active = 0
            events: list[tuple[str, str]] = []

            def fake_run_cli_seq(req: CliRequest, config: RunnerConfig) -> CliResult:
                nonlocal active, max_active
                role = req.step_name.split(":", 1)[1]
                with mu:
                    active += 1
                    max_active = max(max_active, active)
                    events.append(("START", role))
                time.sleep(0.06)
                with mu:
                    events.append(("END", role))
                    active -= 1
                return _verifier_cli_ok(role, self.head_sha)

            with patch.object(state_machine, "run_cli", side_effect=fake_run_cli_seq):
                after_seq = state_machine._handle_verifying(conn, cfg_seq, run_seq, lambda: 1005)

            self.assertEqual(after_seq["state"], "GATING")
            self.assertEqual(max_active, 1)
            self.assertEqual([e[0] for e in events], ["START", "END", "START", "END", "START", "END"])

            # 2. Opt-in max_parallel_verifiers=3 -> all 3 overlap via Barrier(3).
            run_par = self._seed_verifying_run(conn, "run-std-par", specs)
            cfg_par = RunnerConfig(state_dir=self.state_dir, db_path=self.db_path, max_parallel_verifiers=3)
            barrier = threading.Barrier(3, timeout=5.0)
            active_par = 0
            max_active_par = 0

            def fake_run_cli_par(req: CliRequest, config: RunnerConfig) -> CliResult:
                nonlocal active_par, max_active_par
                role = req.step_name.split(":", 1)[1]
                with mu:
                    active_par += 1
                    max_active_par = max(max_active_par, active_par)
                try:
                    barrier.wait()
                finally:
                    with mu:
                        active_par -= 1
                return _verifier_cli_ok(role, self.head_sha)

            with patch.object(state_machine, "run_cli", side_effect=fake_run_cli_par):
                after_par = state_machine._handle_verifying(conn, cfg_par, run_par, lambda: 1006)

            self.assertEqual(after_par["state"], "GATING")
            self.assertEqual(max_active_par, 3)

    def test_code_review_deep_finders_serialized_by_default_and_parallel_when_opted_in(self):
        (self.repo / "src" / "app.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
        specs = verifiers.normalize_verification_specs(verify_deep_code=True)
        with closing(store.connect(self.db_path)) as conn:
            # 1. Default max_parallel_verifiers=1 -> finder1 and finder2 run sequentially without overlap.
            run_seq = self._seed_verifying_run(conn, "run-deep-seq", specs)
            cfg_seq = RunnerConfig(state_dir=self.state_dir, db_path=self.db_path)

            mu = threading.Lock()
            active = 0
            max_active = 0
            finder_events: list[tuple[str, str]] = []

            def fake_cli_seq(req: CliRequest, config: RunnerConfig) -> CliResult:
                nonlocal active, max_active
                tag = req.step_name.rsplit(":", 1)[-1]
                if tag in ("finder1", "finder2"):
                    with mu:
                        active += 1
                        max_active = max(max_active, active)
                        finder_events.append(("START", tag))
                    time.sleep(0.06)
                    with mu:
                        finder_events.append(("END", tag))
                        active -= 1
                    return _verifier_cli_ok(tag, self.head_sha)
                return _verifier_cli_ok("code-reviewer", self.head_sha)

            with patch.object(verifiers, "run_cli", side_effect=fake_cli_seq):
                after_seq = state_machine._handle_verifying(conn, cfg_seq, run_seq, lambda: 1010)

            self.assertEqual(after_seq["state"], "GATING")
            self.assertEqual(after_seq["context"]["verification_results"]["code-reviewer"]["verdict"], "pass")
            self.assertEqual(max_active, 1)
            self.assertEqual([e[0] for e in finder_events], ["START", "END", "START", "END"])

            # 2. Opt-in max_parallel_verifiers=2 -> finder1 and finder2 overlap concurrently.
            run_par = self._seed_verifying_run(conn, "run-deep-par", specs)
            cfg_par = RunnerConfig(state_dir=self.state_dir, db_path=self.db_path, max_parallel_verifiers=2)
            barrier = threading.Barrier(2, timeout=5.0)
            active_par = 0
            max_active_par = 0

            def fake_cli_par(req: CliRequest, config: RunnerConfig) -> CliResult:
                nonlocal active_par, max_active_par
                tag = req.step_name.rsplit(":", 1)[-1]
                if tag in ("finder1", "finder2"):
                    with mu:
                        active_par += 1
                        max_active_par = max(max_active_par, active_par)
                    try:
                        barrier.wait()
                    finally:
                        with mu:
                            active_par -= 1
                    return _verifier_cli_ok(tag, self.head_sha)
                return _verifier_cli_ok("code-reviewer", self.head_sha)

            with patch.object(verifiers, "run_cli", side_effect=fake_cli_par):
                after_par = state_machine._handle_verifying(conn, cfg_par, run_par, lambda: 1011)

            self.assertEqual(after_par["state"], "GATING")
            self.assertEqual(max_active_par, 2)

    def test_egm_docs_lenses_serialized_by_default_and_parallel_when_opted_in(self):
        egm_root = _create_egm_plugin(self.root / "egm-plugin")
        specs = [{
            "role": "docs-auditor",
            "strategy": "egm-docs",
            "read_only": True,
            "resources": [],
            "profile": None,
            "required": True,
            "target_files": ["docs/guide.md"],
            "preset": "light",
            "lenses": ["comprehension", "codebase-details", "style"],
            "goldfish_context": [],
        }]
        with closing(store.connect(self.db_path)) as conn:
            # 1. Default max_parallel_verifiers=1 -> all 3 lenses run sequentially without overlap.
            run_seq = self._seed_verifying_run(conn, "run-egm-seq", specs)
            cfg_seq = RunnerConfig(state_dir=self.state_dir, db_path=self.db_path, egm_plugin_root=egm_root)

            mu = threading.Lock()
            active = 0
            max_active = 0
            lens_events: list[tuple[str, str]] = []

            def fake_cli_seq(req: CliRequest, config: RunnerConfig) -> CliResult:
                nonlocal active, max_active
                tag = req.step_name.rsplit(":", 1)[-1]
                if tag != "synth":
                    with mu:
                        active += 1
                        max_active = max(max_active, active)
                        lens_events.append(("START", tag))
                    time.sleep(0.06)
                    with mu:
                        lens_events.append(("END", tag))
                        active -= 1
                    return _verifier_cli_ok(tag, self.head_sha)
                return _verifier_cli_ok("docs-auditor", self.head_sha)

            with patch.object(verifiers, "run_cli", side_effect=fake_cli_seq):
                after_seq = state_machine._handle_verifying(conn, cfg_seq, run_seq, lambda: 1020)

            self.assertEqual(after_seq["state"], "GATING")
            self.assertEqual(after_seq["context"]["verification_results"]["docs-auditor"]["verdict"], "pass")
            self.assertEqual(max_active, 1)
            self.assertEqual([e[0] for e in lens_events], ["START", "END", "START", "END", "START", "END"])

            # 2. Opt-in max_parallel_verifiers=3 -> all 3 lenses run concurrently.
            run_par = self._seed_verifying_run(conn, "run-egm-par", specs)
            cfg_par = RunnerConfig(
                state_dir=self.state_dir,
                db_path=self.db_path,
                egm_plugin_root=egm_root,
                max_parallel_verifiers=3,
            )
            barrier = threading.Barrier(3, timeout=5.0)
            active_par = 0
            max_active_par = 0

            def fake_cli_par(req: CliRequest, config: RunnerConfig) -> CliResult:
                nonlocal active_par, max_active_par
                tag = req.step_name.rsplit(":", 1)[-1]
                if tag != "synth":
                    with mu:
                        active_par += 1
                        max_active_par = max(max_active_par, active_par)
                    try:
                        barrier.wait()
                    finally:
                        with mu:
                            active_par -= 1
                    return _verifier_cli_ok(tag, self.head_sha)
                return _verifier_cli_ok("docs-auditor", self.head_sha)

            with patch.object(verifiers, "run_cli", side_effect=fake_cli_par):
                after_par = state_machine._handle_verifying(conn, cfg_par, run_par, lambda: 1021)

            self.assertEqual(after_par["state"], "GATING")
            self.assertEqual(max_active_par, 3)


class SubprocessNicePriorityTests(IsolatedRunnerTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_subprocess_nice_positive_applies_elevated_niceness_and_zero_executes_directly(self):
        probe_log = self.root / "probe.jsonl"
        mock_codex = _write_py_exec(
            self.root / "mock-codex",
            f"""
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
stdin_text = sys.stdin.read()
out_path = Path(args[args.index("-o") + 1])
rec = {{
    "nice": os.getpriority(os.PRIO_PROCESS, 0),
    "cwd": str(Path.cwd()),
    "stdin": stdin_text,
    "no_color": os.environ.get("NO_COLOR"),
}}
with open({str(probe_log)!r}, "a", encoding="utf-8") as f:
    f.write(json.dumps(rec) + "\\n")
out_path.write_text(json.dumps({{
    "status": "completed",
    "changed_files": [],
    "commit_sha": None,
    "test_summary": f"nice={{rec['nice']}}",
    "remaining_issues": [],
    "question": None,
}}), encoding="utf-8")
print(json.dumps({{"type": "thread.started", "thread_id": "thr-nice"}}))
""",
        )
        req = CliRequest(
            run_id="r-nice",
            step_name="exec",
            repo_root=str(self.root),
            executor="codex",
            model="gpt-6.1-sol",
            effort="high",
            prompt="check-nice-prompt",
            read_only=False,
            attempt=1,
        )
        parent_nice = os.getpriority(os.PRIO_PROCESS, 0)

        # 1. Default subprocess_nice=10 wraps with /usr/bin/nice -n 10 and elevates child nice.
        cfg_nice = RunnerConfig(
            state_dir=self.root / "state-10",
            db_path=self.root / "state-10" / "r.sqlite3",
            codex_bin=mock_codex,
            block_on_critical_memory_pressure=False,
        )
        self.assertEqual(cfg_nice.subprocess_nice, 10)
        captured_argvs: list[list[str]] = []
        real_popen = cli_runner.subprocess.Popen

        def spy_popen(argv, *args, **kwargs):
            # A slow launch may also spawn ps to sample the process group's RSS.
            if mock_codex in argv:
                captured_argvs.append(list(argv))
                self.assertTrue(kwargs.get("start_new_session"))
            return real_popen(argv, *args, **kwargs)

        with patch.object(cli_runner.subprocess, "Popen", side_effect=spy_popen):
            res_nice = cli_runner.run_cli(req, cfg_nice)

        self.assertEqual(res_nice.status, "ok", msg=res_nice)
        self.assertEqual(captured_argvs[0][:3], ["/usr/bin/nice", "-n", "10"])
        self.assertEqual(captured_argvs[0][3], mock_codex)

        # 2. subprocess_nice=0 executes cmd.argv directly without /usr/bin/nice.
        cfg_direct = RunnerConfig(
            state_dir=self.root / "state-0",
            db_path=self.root / "state-0" / "r.sqlite3",
            codex_bin=mock_codex,
            block_on_critical_memory_pressure=False,
            subprocess_nice=0,
        )
        with patch.object(cli_runner.subprocess, "Popen", side_effect=spy_popen):
            res_direct = cli_runner.run_cli(req, cfg_direct)

        self.assertEqual(res_direct.status, "ok", msg=res_direct)
        self.assertEqual(captured_argvs[1][0], mock_codex)
        self.assertNotEqual(captured_argvs[1][0], "/usr/bin/nice")

        # 3. Missing /usr/bin/nice falls back cleanly to direct execution.
        with patch.object(cli_runner, "NICE_BIN", "/nonexistent/nice"), \
             patch.object(cli_runner.subprocess, "Popen", side_effect=spy_popen):
            res_fallback = cli_runner.run_cli(req, cfg_nice)
        self.assertEqual(res_fallback.status, "ok", msg=res_fallback)
        self.assertEqual(captured_argvs[2][0], mock_codex)

        probes = [json.loads(line) for line in probe_log.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(probes), 3)
        expected_elevated = min(19 if sys.platform.startswith("linux") else 20, parent_nice + 10)
        self.assertEqual(probes[0]["nice"], expected_elevated)
        self.assertEqual(probes[1]["nice"], parent_nice)
        self.assertEqual(probes[2]["nice"], parent_nice)
        for p in probes:
            self.assertEqual(Path(p["cwd"]).resolve(), self.root.resolve())
            self.assertEqual(p["stdin"], "check-nice-prompt")
            self.assertEqual(p["no_color"], "1")

    def test_subprocess_nice_test_passes_under_elevated_parent_nice_10(self):
        # Guard against macOS os.nice(0) PermissionError at PRIO_MAX (20) when run under nice -n 10.
        if not (os.path.isfile("/usr/bin/nice") and os.access("/usr/bin/nice", os.X_OK)):
            self.skipTest("/usr/bin/nice not available")
        runner_root = Path(__file__).resolve().parents[1]
        env = {
            **os.environ,
            "PYTHONPATH": f"{runner_root / 'src'}{os.pathsep}{runner_root / 'test'}",
        }
        cmd = [
            "/usr/bin/nice",
            "-n",
            "10",
            sys.executable,
            "-B",
            "-m",
            "unittest",
            "test_resource_throttling.SubprocessNicePriorityTests.test_subprocess_nice_positive_applies_elevated_niceness_and_zero_executes_directly",
        ]
        proc = subprocess.run(cmd, cwd=runner_root, env=env, capture_output=True, text=True, timeout=30, check=False)
        self.assertEqual(proc.returncode, 0, msg=f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
