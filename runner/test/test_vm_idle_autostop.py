"""Regression tests for vm-idle-autostop privilege model and fail-safe checks."""
from contextlib import redirect_stdout
import importlib.util
import io
import os
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from runner_test_case import IsolatedRunnerTestCase

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "vm-idle-autostop.py"
_spec = importlib.util.spec_from_file_location("vm_idle_autostop", _SCRIPT)
autostop = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(autostop)


def _make_db(path: Path, rows) -> None:
    for suffix in ("", "-wal", "-shm"):
        try:
            Path(str(path) + suffix).unlink()
        except OSError:
            pass
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE runs (run_id TEXT, state TEXT, updated_at INTEGER, resume_after INTEGER)")
    for row in rows:
        conn.execute("INSERT INTO runs VALUES (?,?,?,?)", row)
    conn.commit()
    conn.close()


class VmIdleAutostopTests(IsolatedRunnerTestCase):
    def _run_main(self) -> int:
        # Capture stdout: --dry-run prints a DRY-RUN line that must not
        # trail unittest's stderr summary under merged stdout+stderr
        # capture (omb-common test-log requires a terminal summary).
        out = io.StringIO()
        with redirect_stdout(out):
            code = autostop.main()
        self._main_output = out.getvalue()
        return code

    def test_db_checks_terminal_quota_and_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "runner.sqlite3"
            now = 1_000_000
            _make_db(db, [("r1", "DONE", 0, None), ("r2", "FAILED", 0, None)])
            self.assertFalse(autostop._db_has_active_or_due_work(db, now, 2700))
            _make_db(db, [("r3", "PAUSED_QUOTA", 0, now + 7200)])
            self.assertFalse(autostop._db_has_active_or_due_work(db, now, 2700))
            _make_db(db, [("r4", "PAUSED_QUOTA", 0, now + 60)])
            self.assertTrue(autostop._db_has_active_or_due_work(db, now, 2700))
            _make_db(db, [("r5", "EXECUTING", now - 10, None)])
            self.assertTrue(autostop._db_has_active_or_due_work(db, now, 2700))
            link = root / "link.sqlite3"
            link.symlink_to(db)
            self.assertTrue(autostop._db_has_active_or_due_work(link, now, 2700))

    def test_run_slot_symlink_or_wrong_owner_fails_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            locks = root / "locks"
            locks.mkdir()
            target = root / "target.lock"
            target.write_text("")
            (locks / "run-slot-0.lock").symlink_to(target)
            self.assertTrue(autostop._any_run_slot_locked(locks))
            (locks / "run-slot-0.lock").unlink()
            slot = locks / "run-slot-0.lock"
            slot.write_text("")
            self.assertFalse(autostop._any_run_slot_locked(locks, os.getuid()))
            self.assertTrue(autostop._any_run_slot_locked(locks, os.getuid() + 4242))

    def test_drop_privileges_sets_gid_before_euid(self):
        pw = Mock(pw_name="svc", pw_gid=1234, pw_uid=4321)
        manager = Mock()
        with (patch.object(autostop.os, "geteuid", return_value=0),
              patch.object(autostop.os, "initgroups") as initgroups,
              patch.object(autostop.os, "setgid") as setgid,
              patch.object(autostop.os, "seteuid") as seteuid):
            manager.attach_mock(initgroups, "initgroups")
            manager.attach_mock(setgid, "setgid")
            manager.attach_mock(seteuid, "seteuid")
            self.assertTrue(autostop._drop_privileges(pw))
        self.assertEqual([c[0] for c in manager.mock_calls],
                         ["initgroups", "setgid", "seteuid"])
        seteuid.assert_called_once_with(4321)

    def test_main_drops_privileges_before_touching_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            (state / "locks").mkdir(parents=True)
            (state / "locks" / "admission.lock").write_text("")
            _make_db(state / "runner.sqlite3", [("r1", "DONE", 0, None)])
            manager = Mock()
            pw = Mock(pw_name="svc", pw_gid=os.getgid(), pw_uid=os.getuid(), pw_dir=str(root))
            with (patch.object(autostop.pwd, "getpwnam", return_value=pw),
                  patch.object(autostop, "_drop_privileges", return_value=True) as drop,
                  patch.object(autostop, "_uptime_sec", return_value=999999.0),
                  patch.object(autostop, "_db_has_active_or_due_work", return_value=False) as dbcheck,
                  patch.object(autostop, "_any_run_slot_locked", return_value=False) as slotcheck,
                  patch.object(autostop, "_recent_pty_activity", return_value=False),
                  patch.object(autostop, "_is_owned_regular", return_value=True),
                  patch.object(autostop.os, "geteuid", return_value=os.getuid())):
                manager.attach_mock(drop, "drop")
                manager.attach_mock(dbcheck, "dbcheck")
                manager.attach_mock(slotcheck, "slotcheck")
                with patch.object(sys, "argv", ["autostop", "--user", "svc",
                                                 "--state-dir", str(state), "--dry-run"]):
                    self.assertEqual(self._run_main(), 0)
            self.assertIn("DRY-RUN would poweroff", self._main_output)
            names = [c[0] for c in manager.mock_calls]
            self.assertLess(names.index("drop"), names.index("dbcheck"))
            self.assertLess(names.index("drop"), names.index("slotcheck"))


    def test_main_default_state_dir_uses_pw_dir_not_home_literal(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pw_dir = root / "actual-home"
            state = pw_dir / "Developer/agent_machinery/runner/state"
            (state / "locks").mkdir(parents=True)
            (state / "locks" / "admission.lock").write_text("")
            pw = Mock(pw_name="svc", pw_gid=os.getgid(), pw_uid=os.getuid(), pw_dir=str(pw_dir))
            captured = {}
            def fake_dbcheck(db_path, now, idle_sec, uid=None):
                captured["db"] = db_path
                return False
            with (patch.object(autostop.pwd, "getpwnam", return_value=pw),
                  patch.object(autostop, "_VM_MACHINERY_ROOT_FILE", root / "no-machinery-root"),
                  patch.object(autostop, "_drop_privileges", return_value=True),
                  patch.object(autostop, "_uptime_sec", return_value=999999.0),
                  patch.object(autostop, "_db_has_active_or_due_work", side_effect=fake_dbcheck),
                  patch.object(autostop, "_any_run_slot_locked", return_value=False),
                  patch.object(autostop, "_recent_pty_activity", return_value=False),
                  patch.object(autostop, "_is_owned_regular", return_value=True),
                  patch.object(autostop.os, "geteuid", return_value=os.getuid()),
                  patch.dict(os.environ, {}, clear=True)):
                with patch.object(sys, "argv", ["autostop", "--user", "svc", "--dry-run"]):
                    self.assertEqual(self._run_main(), 0)
            self.assertEqual(captured["db"], state / "runner.sqlite3")
            self.assertNotIn("/home/svc", str(captured["db"]))

    def test_persisted_machinery_root_discovery_and_state_dir_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pw_dir = root / "actual-home"
            custom_root = root / "custom-machinery"
            custom_state = custom_root / "runner/state"
            (custom_state / "locks").mkdir(parents=True)
            (custom_state / "locks" / "admission.lock").write_text("")
            persisted = root / "machinery-root"
            persisted.write_text(f"{custom_root}\n", encoding="utf-8")
            pw = Mock(pw_name="svc", pw_gid=os.getgid(), pw_uid=os.getuid(), pw_dir=str(pw_dir))
            captured = {}

            def fake_dbcheck(db_path, now, idle_sec, uid=None):
                captured["db"] = db_path
                return False

            with (patch.object(autostop.pwd, "getpwnam", return_value=pw),
                  patch.object(autostop, "_VM_MACHINERY_ROOT_FILE", persisted),
                  patch.object(autostop, "_drop_privileges", return_value=True),
                  patch.object(autostop, "_uptime_sec", return_value=999999.0),
                  patch.object(autostop, "_db_has_active_or_due_work", side_effect=fake_dbcheck),
                  patch.object(autostop, "_any_run_slot_locked", return_value=False),
                  patch.object(autostop, "_recent_pty_activity", return_value=False),
                  patch.object(autostop, "_is_owned_regular", return_value=True),
                  patch.object(autostop.os, "geteuid", return_value=os.getuid()),
                  patch.dict(os.environ, {}, clear=True)):
                # Without --state-dir or OMB_REMOTE_MACHINERY_ROOT, reads persisted root file.
                with patch.object(sys, "argv", ["autostop", "--user", "svc", "--dry-run"]):
                    self.assertEqual(self._run_main(), 0)
                self.assertEqual(captured["db"], custom_state / "runner.sqlite3")

                # OMB_REMOTE_MACHINERY_ROOT overrides persisted root file.
                env_root = root / "env-machinery"
                env_state = env_root / "runner/state"
                (env_state / "locks").mkdir(parents=True)
                (env_state / "locks" / "admission.lock").write_text("")
                with patch.dict(os.environ, {"OMB_REMOTE_MACHINERY_ROOT": str(env_root)}, clear=True), \
                        patch.object(sys, "argv", ["autostop", "--user", "svc", "--dry-run"]):
                    self.assertEqual(self._run_main(), 0)
                self.assertEqual(captured["db"], env_state / "runner.sqlite3")

                # Invalid persisted values (relative / traversal / symlink) fail safe with exit 2.
                for bad in ("relative/root\n", f"{root}/a/../b\n"):
                    persisted.write_text(bad, encoding="utf-8")
                    with patch.object(sys, "argv", ["autostop", "--user", "svc", "--dry-run"]):
                        self.assertEqual(self._run_main(), 2)
                persisted.write_text(f"{custom_root}\n", encoding="utf-8")
                sym = root / "machinery-root-link"
                sym.symlink_to(persisted)
                with patch.object(autostop, "_VM_MACHINERY_ROOT_FILE", sym), \
                        patch.object(sys, "argv", ["autostop", "--user", "svc", "--dry-run"]):
                    self.assertEqual(self._run_main(), 2)

                # --state-dir rejects ".." segments and relative paths.
                for bad_state in ("relative/state", f"{root}/a/../state"):
                    with patch.object(sys, "argv", ["autostop", "--user", "svc",
                                                     "--state-dir", bad_state, "--dry-run"]):
                        self.assertEqual(self._run_main(), 2)


    def test_absent_db_is_idle_but_anomalies_fail_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertFalse(autostop._db_has_active_or_due_work(
                root / "nope.sqlite3", 1_000_000, 2700))
            dbdir = root / "dbdir.sqlite3"
            dbdir.mkdir()
            self.assertTrue(autostop._db_has_active_or_due_work(
                dbdir, 1_000_000, 2700))

    def test_terminal_and_paused_approval_recency_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "runner.sqlite3"
            now = 1_000_000
            _make_db(db, [("r1", "DONE", now - 10, None)])
            self.assertTrue(autostop._db_has_active_or_due_work(db, now, 2700))
            _make_db(db, [("r1", "DONE", now - 7200, None)])
            self.assertFalse(autostop._db_has_active_or_due_work(db, now, 2700))
            _make_db(db, [("r2", "PAUSED_APPROVAL", now - 10, None)])
            self.assertTrue(autostop._db_has_active_or_due_work(db, now, 2700))
            _make_db(db, [("r2", "PAUSED_APPROVAL", now - 7200, None)])
            self.assertFalse(autostop._db_has_active_or_due_work(db, now, 2700))
            _make_db(db, [("r3", "FAILED", now - 60, None)])
            self.assertTrue(autostop._db_has_active_or_due_work(db, now, 2700))

    def test_transfer_activity_fence(self):
        import time as _time
        with tempfile.TemporaryDirectory() as tmp:
            locks = Path(tmp) / "locks"
            locks.mkdir()
            self.assertFalse(autostop._transfer_activity_recent(locks, _time.time(), 2700))
            act = locks / "transfer.activity"
            act.write_text("")
            self.assertTrue(autostop._transfer_activity_recent(
                locks, _time.time(), 2700, os.getuid()))
            old = _time.time() - 7200
            os.utime(act, (old, old))
            self.assertFalse(autostop._transfer_activity_recent(
                locks, _time.time(), 2700, os.getuid()))
            act.unlink()
            act.symlink_to(locks)
            self.assertTrue(autostop._transfer_activity_recent(locks, _time.time(), 2700))

    def test_main_fresh_vm_without_lock_or_db_powers_off(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            state.mkdir()
            pw = Mock(pw_name="svc", pw_gid=os.getgid(), pw_uid=os.getuid(), pw_dir=str(root))
            with (patch.object(autostop.pwd, "getpwnam", return_value=pw),
                  patch.object(autostop, "_drop_privileges", return_value=True),
                  patch.object(autostop, "_uptime_sec", return_value=999999.0),
                  patch.object(autostop, "_recent_pty_activity", return_value=False),
                  patch.object(autostop.os, "geteuid", return_value=os.getuid())):
                with patch.object(sys, "argv", ["autostop", "--user", "svc",
                                                 "--state-dir", str(state), "--dry-run"]):
                    self.assertEqual(self._run_main(), 0)
            self.assertIn("DRY-RUN would poweroff", self._main_output)
            self.assertTrue((state / "locks" / "admission.lock").is_file())
            self.assertEqual((state / "locks").stat().st_mode & 0o777, 0o700)

    def test_vm_worker_protects_checkout_before_runner_admission(self):
        vm = runpy.run_path(str(_SCRIPT.parents[1] / "bin/omb-vm-merge-gate"))
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        state = root / "runner/state"
        state.mkdir(parents=True)
        pw = Mock(pw_name="svc", pw_gid=os.getgid(), pw_uid=os.getuid(), pw_dir=str(root))
        self.enterContext(patch.object(autostop.pwd, "getpwnam", return_value=pw))
        self.enterContext(patch.object(autostop, "_drop_privileges", return_value=True))
        self.enterContext(patch.object(autostop, "_uptime_sec", return_value=999999.0))
        self.enterContext(patch.object(autostop, "_recent_pty_activity", return_value=False))
        self.enterContext(patch.object(sys, "argv", ["autostop", "--user", "svc",
                                                     "--state-dir", str(state), "--dry-run"]))
        self.enterContext(patch.dict(os.environ, OMB_REMOTE_MACHINERY_ROOT=str(root)))
        self.enterContext(patch("platform.system", return_value="Linux"))
        self.enterContext(patch("platform.machine", return_value="x86_64"))
        request = dict(base="a"*40, head="b"*40, merge="c"*40, pr=1, policy="d"*64)
        coding = dict(base="a"*40, task="t", authorize=True, plan=dict(
            plan_id="plan", tasks=[dict(task_id="t", write_paths=["runner/src/example.py"])]))
        gate = Mock()
        gate.trusted_policy_digest.return_value = request["policy"]
        self.enterContext(patch.dict(vm["execute"].__globals__, {
            "_VM_AUTOSTOP": _SCRIPT, "_VM_LIB": _SCRIPT.parents[1] / "src/omb_runner",
            "publisher": lambda runtime: gate, "trusted_runtime": Mock(),
        }))
        observations = []

        def during_checkout(*args, **kwargs):
            self.assertEqual(self._run_main(), 0)
            observations.append("would poweroff" in self._main_output)
            raise TimeoutError("fixture checkout interrupted")

        gate.candidate_checkout.side_effect = during_checkout
        with self.assertRaises(TimeoutError):
            vm["execute"](request, root)
        vm["execute"].__globals__["trusted_runtime"].side_effect = during_checkout
        with self.assertRaises(TimeoutError):
            vm["start_remote"](root, coding)
        self.assertEqual(self._run_main(), 0)
        self.assertIn("would poweroff", self._main_output)
        self.assertEqual(observations, [False, False])

    def test_machinery_root_policy_unified(self):
        from omb_runner import state_machine as sm
        for bad in ("/", "/onlyone", "/a/b c", "/a/b\nc", "/a/../b", "relative/x"):
            self.assertIsNone(sm._validated_machinery_root(bad), bad)
            self.assertIsNone(autostop._validated_abs_path(Path(bad), min_parts=3), bad)
        self.assertIsNotNone(sm._validated_machinery_root("/home/u/agent_machinery"))
        # Oversized persisted root fails closed (bounded read), like state_machine.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            persisted = root / "machinery-root"
            persisted.write_text("/" + "a" * 5000 + "\n")
            pw = Mock(pw_dir=str(root))
            with patch.object(autostop, "_VM_MACHINERY_ROOT_FILE", persisted), \
                    patch.dict(os.environ, {}, clear=True):
                self.assertIsNone(autostop._resolve_state_dir(None, pw))
            persisted.write_text("/\n")
            with patch.object(autostop, "_VM_MACHINERY_ROOT_FILE", persisted), \
                    patch.dict(os.environ, {}, clear=True):
                self.assertIsNone(autostop._resolve_state_dir(None, pw))

    def test_runner_and_autostop_share_machinery_root_resolution(self):
        from omb_runner import machinery_root, state_machine as sm
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            custom_root = root / "custom_machinery"
            persisted = root / "machinery-root"
            persisted.write_text(str(custom_root) + "\n")
            autostop_bin = root / "omb-idle-autostop"
            autostop_bin.write_text("#!/bin/sh\n")
            pw = Mock(pw_dir=str(root))
            with (patch.object(autostop, "_VM_MACHINERY_ROOT_FILE", persisted),
                  patch.object(sm, "_VM_MACHINERY_ROOT_FILE", persisted),
                  patch.object(sm, "_VM_AUTOSTOP_BIN", autostop_bin),
                  patch.object(sm.pwd, "getpwuid", return_value=pw),
                  patch.object(Path, "is_file", return_value=True),
                  patch.dict(os.environ, {}, clear=True)):
                expected = custom_root / "runner/state"
                self.assertEqual(
                    machinery_root.resolve_vm_state_dir(home_dir=str(root), persisted_file=persisted),
                    expected,
                )
                self.assertEqual(autostop._resolve_state_dir(None, pw), expected)
                self.assertEqual(sm._vm_state_dir(Mock()), expected)
            # Symlink persisted root is rejected by both processes.
            sym = root / "sym-root"
            sym.symlink_to(persisted)
            with (patch.object(autostop, "_VM_MACHINERY_ROOT_FILE", sym),
                  patch.object(sm, "_VM_MACHINERY_ROOT_FILE", sym),
                  patch.object(sm, "_VM_AUTOSTOP_BIN", autostop_bin),
                  patch.object(sm.pwd, "getpwuid", return_value=pw),
                  patch.object(Path, "is_file", return_value=True),
                  patch.dict(os.environ, {}, clear=True)):
                self.assertIsNone(autostop._resolve_state_dir(None, pw))
                with self.assertRaisesRegex(sm.RunnerError, "invalid_vm_machinery_root"):
                    sm._vm_state_dir(Mock())

    def test_preview_policy_skips_admission_lock(self):
        from unittest.mock import MagicMock
        from omb_runner import state_machine as sm
        cfg = MagicMock()
        with patch.object(sm, "_run_admission", side_effect=AssertionError("lock touched")), \
                patch.object(sm, "_start_run_impl", return_value={"status": "preview"}) as impl:
            self.assertEqual(sm.start_run(None, cfg, preview_policy=True), {"status": "preview"})
            impl.assert_called_once()
        with patch.object(sm, "_run_admission", side_effect=AssertionError("lock touched")), \
                patch.object(sm, "_start_review_run_impl", return_value={"status": "preview"}) as impl:
            self.assertEqual(sm.start_review_run(None, cfg, preview_policy=True), {"status": "preview"})
            impl.assert_called_once()

    def test_install_machinery_root_normalization_matches_runner(self):
        from omb_runner import state_machine as sm
        scripts = Path(__file__).resolve().parents[1] / "scripts"
        helper = scripts / "normalize-machinery-root.py"
        self.assertTrue(helper.is_file())
        for value in ("/opt", "/opt/", "/opt/.", "/home/u/agent_machinery/",
                      "/home/u/./agent_machinery", "/a/b", "relative/x", "/a/../b",
                      "/a/b c", "/home/u/agent_machinery"):
            proc = subprocess.run([sys.executable, "-I", "-B", str(helper), value],
                                  capture_output=True, text=True, timeout=30)
            expected = sm._validated_machinery_root(value)
            if expected is None:
                self.assertNotEqual(proc.returncode, 0, value)
            else:
                self.assertEqual(proc.returncode, 0, value)
                self.assertEqual(proc.stdout.strip(), str(expected))
        setup = (scripts / "setup-agent-vm.sh").read_text(encoding="utf-8")
        self.assertIn("normalize-machinery-root.py", setup)
        self.assertIn("--state-dir ${machinery_root}/runner/state", setup)

    def test_systemd_unsafe_roots_rejected_and_vm_target_canonicalized(self):
        from omb_runner import remote_vm, state_machine as sm
        helper = _SCRIPT.with_name("normalize-machinery-root.py")
        pw = Mock(pw_dir="/home/u")
        canonical = remote_vm.RemoteVmConfig(enabled=True, project="test", remote_machinery_root="/home/u/mach")
        for value in ("/home/u/./mach///", "/home//u/mach", "/home/u/%n", "/home/u/a'b", '/home/u/a"b'):
            with self.subTest(value=value):
                cfg = remote_vm.RemoteVmConfig(enabled=True, project="test", remote_machinery_root=value)
                proc = subprocess.run([sys.executable, "-IB", str(helper), value],
                                      capture_output=True, text=True, timeout=30)
                with patch.dict(os.environ, {"OMB_REMOTE_MACHINERY_ROOT": value}, clear=True):
                    idle_state = autostop._resolve_state_dir(None, pw)
                if any(ch in value for ch in "%'\""):
                    self.assertIsNone(sm._validated_machinery_root(value))
                    self.assertEqual(proc.returncode, 2)
                    self.assertIsNone(idle_state)
                    with self.assertRaises(ValueError):
                        cfg.require_target()
                else:
                    cfg.require_target()
                    self.assertEqual(cfg.target, canonical.target)
                    self.assertEqual(idle_state, Path(canonical.remote_state_dir))
                    self.assertEqual(proc.stdout.strip(), canonical.remote_machinery_root)

    def test_publisher_state_db_blocks_poweroff(self):
        import time as _time
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            (state / "locks").mkdir(parents=True)
            (state / "locks" / "admission.lock").write_text("")
            publisher = state / "github-merge-gate"
            publisher.mkdir()
            _make_db(publisher / "runner.sqlite3", [
                ("p1", "EXECUTING", int(_time.time()), None),
            ])
            pw = Mock(pw_name="svc", pw_gid=os.getgid(), pw_uid=os.getuid(), pw_dir=str(root))
            with (patch.object(autostop.pwd, "getpwnam", return_value=pw),
                  patch.object(autostop, "_drop_privileges", return_value=True),
                  patch.object(autostop, "_uptime_sec", return_value=999999.0),
                  patch.object(autostop, "_recent_pty_activity", return_value=False),
                  patch.object(autostop, "_is_owned_regular", return_value=True),
                  patch.object(autostop.os, "geteuid", return_value=os.getuid())):
                with patch.object(sys, "argv", ["autostop", "--user", "svc",
                                                 "--state-dir", str(state), "--dry-run"]):
                    self.assertEqual(self._run_main(), 0)
            self.assertNotIn("DRY-RUN would poweroff", self._main_output)

    def test_cli_opens_db_only_inside_shared_admission_fence(self):
        from contextlib import contextmanager
        from omb_runner import cli, state_machine as sm
        events = []

        @contextmanager
        def fake_admission(_config):
            events.append("admission")
            yield
            events.append("admission_exit")

        def fake_connect(_path, *, read_only=False):
            events.append("read" if read_only else "connect")
            raise ValueError("stop-before-db")

        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            state.mkdir()
            (state / "runner.sqlite3").write_text("")
            with (patch.object(sm, "_run_admission", side_effect=fake_admission),
                  patch.object(cli.store, "connect", side_effect=fake_connect),
                  redirect_stdout(io.StringIO())):
                # Direct CLI execution opens the DB only after admission.
                events.clear()
                rc = cli.main(["--state-dir", str(state), "status", "--run-id", "r"])
                self.assertEqual(rc, 2)
                self.assertEqual(events[:2], ["admission", "read"])
                events.clear()
                rc = cli.main(["--state-dir", str(state), "list"])
                self.assertEqual(rc, 2)
                self.assertEqual(events[:2], ["admission", "read"])
                # resume --due also acquires admission before opening/migrating the DB.
                events.clear()
                rc = cli.main(["--state-dir", str(state), "resume", "--due"])
                self.assertEqual(rc, 2)
                self.assertEqual(events[:2], ["admission", "connect"])

    def test_admission_lock_rejects_fifo_without_blocking(self):
        from omb_runner import state_machine as sm
        if not hasattr(os, "mkfifo"):
            self.fail("mkfifo required for admission lock test")
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            locks = state / "locks"
            locks.mkdir(parents=True)
            os.mkfifo(locks / "admission.lock")
            with self.assertRaises(OSError):
                with sm._admission_lock(state):
                    self.fail("entered FIFO admission lock")

    def test_start_run_and_review_wrap_admission(self):
        from contextlib import contextmanager
        from unittest.mock import MagicMock
        from omb_runner import state_machine as sm
        seen = []

        @contextmanager
        def fake_admission(config):
            seen.append("enter")
            yield
            seen.append("exit")

        conn = MagicMock()
        config = MagicMock()
        with (patch.object(sm, "_run_admission", side_effect=fake_admission),
              patch.object(sm, "_start_run_impl", return_value={"state": "DONE"}) as impl):
            self.assertEqual(sm.start_run(conn, config, run_id="r"), {"state": "DONE"})
            impl.assert_called_once()
        self.assertEqual(seen, ["enter", "exit"])
        seen.clear()
        with (patch.object(sm, "_run_admission", side_effect=fake_admission),
              patch.object(sm, "_start_review_run_impl", return_value={"state": "DONE"}) as impl):
            self.assertEqual(sm.start_review_run(conn, config, run_id="r"), {"state": "DONE"})
            impl.assert_called_once()
        self.assertEqual(seen, ["enter", "exit"])

    def test_resume_and_approve_run_now_check_admission_before_mutating(self):
        from contextlib import contextmanager
        from omb_runner import config as runner_config, state_machine as sm, store

        @contextmanager
        def fenced_admission(_config):
            raise sm.RunnerError("vm_shutdown_pending")
            yield  # pragma: no cover

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = runner_config.RunnerConfig.from_env(state_dir=root / "state")
            conn = store.connect(cfg.db_path)
            try:
                task = {"task_id": "t1", "write_paths": ["a.py"], "resources": []}
                # 1. PAUSED_QUOTA run stays PAUSED_QUOTA with no leases when fenced.
                quota_ctx = {"task_snapshot": task, "paused_from_state": "EXECUTING"}
                store.create_run(
                    conn, run_id="r-quota", work_item_id=None, plan_id="p",
                    task_id="t1", repo_root=str(root), base_sha="a" * 40,
                    context=quota_ctx, authorized=True, max_retries=2, now=100,
                )
                for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
                    store.commit_step(conn, "r-quota", next_state=st, reason=st.lower(), context=quota_ctx, now=100)
                store.commit_step(
                    conn, "r-quota", next_state="PAUSED_QUOTA", reason="quota",
                    context=quota_ctx, pause_reason="quota_429", resume_after=100, now=100,
                )
                with patch.object(sm, "_run_admission", side_effect=fenced_admission):
                    with self.assertRaises(sm.RunnerError) as exc:
                        sm.resume_run(conn, cfg, "r-quota", now_fn=lambda: 200)
                self.assertEqual(str(exc.exception), "vm_shutdown_pending")
                run_q = store.load_run(conn, "r-quota")
                self.assertEqual(run_q["state"], "PAUSED_QUOTA")
                leases_q = conn.execute("SELECT COUNT(*) FROM resource_leases WHERE run_id = ?", ("r-quota",)).fetchone()[0]
                self.assertEqual(leases_q, 0)

                # 2. PAUSED_APPROVAL run stays PAUSED_APPROVAL with approval unconsumed on run_now=True.
                pending_ctx = {
                    "task_snapshot": task,
                    "pending_approval_step": "MODEL_SELECTED",
                    "question": "proceed?",
                }
                store.create_run(
                    conn, run_id="r-app", work_item_id=None, plan_id="p",
                    task_id="t1", repo_root=str(root), base_sha="a" * 40,
                    context=pending_ctx, authorized=False, max_retries=2, now=100,
                )
                store.commit_step(conn, "r-app", next_state="PLAN_VALIDATED", reason="plan", context=pending_ctx, now=100)
                store.commit_step(
                    conn, "r-app", next_state="PAUSED_APPROVAL", reason="approval",
                    context=pending_ctx, pause_reason="needs_approval", now=100,
                )
                with patch.object(sm, "_run_admission", side_effect=fenced_admission):
                    with self.assertRaises(sm.RunnerError) as exc:
                        sm.approve_run(conn, cfg, "r-app", run_now=True, now_fn=lambda: 200)
                self.assertEqual(str(exc.exception), "vm_shutdown_pending")
                run_a = store.load_run(conn, "r-app")
                self.assertEqual(run_a["state"], "PAUSED_APPROVAL")
                self.assertFalse(run_a["authorized"])
                self.assertEqual(run_a["context"]["pending_approval_step"], "MODEL_SELECTED")
                leases_a = conn.execute("SELECT COUNT(*) FROM resource_leases WHERE run_id = ?", ("r-app",)).fetchone()[0]
                self.assertEqual(leases_a, 0)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
