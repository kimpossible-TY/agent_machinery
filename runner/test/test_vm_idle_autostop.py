"""Regression tests for vm-idle-autostop privilege model and fail-safe checks."""
from contextlib import redirect_stdout
import importlib.util
import io
import os
from pathlib import Path
import sqlite3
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


if __name__ == "__main__":
    unittest.main()
