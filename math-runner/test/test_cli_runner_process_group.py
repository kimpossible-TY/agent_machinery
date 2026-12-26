"""Regression: math cli_runner must terminate the process group on BaseException."""
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from math_runner.adapters import CliRequest
from math_runner.cli_runner import run_cli
from math_runner.config import MathRunnerConfig


class CliRunnerProcessGroupTests(unittest.TestCase):
    def test_run_cli_terminates_process_group_on_wait_keyboard_interrupt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pid_file = root / "child.pid"
            bin_path = root / "mock-opencode"
            bin_path.write_text(
                f"#!{sys.executable} -B\n"
                "import os, time\n"
                f"open({str(pid_file)!r}, 'w').write(str(os.getpid()))\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            bin_path.chmod(0o755)
            cfg = MathRunnerConfig(state_dir=root / "state", opencode_bin=str(bin_path))
            req = CliRequest(
                run_id="ki-test", step_name="exec", repo_root=str(root),
                executor="opencode", model="test/model", effort=None, prompt="hi",
                timeout_sec=30,
            )
            def interrupted_wait(*args, **kwargs):
                time.sleep(0.5)
                raise KeyboardInterrupt

            with patch("math_runner.cli_runner._wait_group", side_effect=interrupted_wait):
                with self.assertRaises(KeyboardInterrupt):
                    run_cli(req, cfg)
            pid = int(pid_file.read_text())
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.killpg(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                os.killpg(pid, 9)
                self.fail("spawned process group leaked after KeyboardInterrupt")
            with self.assertRaises(ProcessLookupError):
                os.killpg(pid, 0)


if __name__ == "__main__":
    unittest.main()
