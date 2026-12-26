"""Shared process-group wait/termination policy tests (runner copy)."""
import os
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path

from omb_runner import integrations
from omb_runner.process_groups import terminate_process_group, wait_group


class ProcessGroupPolicyTests(unittest.TestCase):
    def test_standalone_runners_share_process_group_contract(self):
        root = Path(__file__).resolve().parents[2]
        math = root / "math-runner/src/math_runner/process_groups.py"
        if not (root / "math-runner").is_dir():
            self.skipTest("standalone Runner checkout")
        self.assertEqual((root / "runner/src/omb_runner/process_groups.py").read_bytes(),
                         math.read_bytes())

    def _spawn(self, script):
        return subprocess.Popen(
            ["/bin/sh", "-c", script],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
        )

    def test_terminate_kills_background_group_members(self):
        proc = self._spawn("sleep 30 & wait")
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.killpg(proc.pid, 0)
                    break
                except ProcessLookupError:
                    time.sleep(0.02)
            started = time.monotonic()
            terminate_process_group(proc, grace_sec=2)
            self.assertLess(time.monotonic() - started, 10)
            self.assertIsNotNone(proc.poll())
            with self.assertRaises(ProcessLookupError):
                os.killpg(proc.pid, 0)
        finally:
            if proc.poll() is None:
                terminate_process_group(proc, grace_sec=1)

    def test_wait_group_returns_after_background_writer_exits(self):
        proc = self._spawn("sleep 0.3 & exit 0")
        code = wait_group(proc, timeout=10)
        self.assertEqual(code, 0)

    def _run_posix(self, command, **kwargs):
        with patch.object(
            integrations, "_resolve_shell_command",
            side_effect=lambda cmd: ["/bin/sh", "-c", cmd],
        ):
            return integrations.run_verification_command(command, **kwargs)

    def test_timeout_after_leader_exit_stops_its_writer(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "background.log"
            code, timed_out = self._run_posix(
                "echo $$; sleep 30 & exit 0", repo_root=folder, log_path=log,
                timeout_sec=1,
            )
            self.assertEqual((code, timed_out), (-1, True))
            with self.assertRaises(ProcessLookupError):
                os.killpg(int(log.read_text().strip()), 0)

    def test_verification_command_waits_for_background_work(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "out.log"
            started = time.monotonic()
            code, timed_out = self._run_posix(
                "sleep 0.3 & printf done", repo_root=folder, log_path=log,
                timeout_sec=15,
            )
            self.assertEqual((code, timed_out), (0, False))
            self.assertGreaterEqual(time.monotonic() - started, 0.25)


if __name__ == "__main__":
    unittest.main()
