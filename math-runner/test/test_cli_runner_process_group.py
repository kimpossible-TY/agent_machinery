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
    def test_reused_attempt_ignores_previous_worker_result(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mock = root / "codex"
            mock.write_text(f"#!{sys.executable} -B\nprint('{{}}')\n")
            mock.chmod(0o755)
            msg = root / "exec-attempt-1.last-message.json"
            previous = '{"status":"blocked","summary":"earlier attempt"}'
            msg.write_text(previous)
            req = CliRequest(run_id="same", step_name="exec", repo_root=str(root),
                             executor="codex", model="test", effort=None, prompt="work", log_dir=str(root))
            result = run_cli(req, MathRunnerConfig(state_dir=root / "state", codex_bin=str(mock)))
            self.assertEqual(result.structured_output["summary"], "cli_exited_0")
            self.assertEqual(msg.read_text(), previous)
            self.assertNotEqual(Path(result.stdout_log_path).name, "exec-attempt-1.stdout.log")

    def test_run_cli_terminates_process_group_on_wait_keyboard_interrupt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pid_file = root / "child.pid"
            bin_path = root / "mock-opencode"
            bin_path.write_text(
                f"#!{sys.executable} -B\n"
                "import os, time\n"
                f"path = {str(pid_file)!r}\n"
                "tmp = path + '.tmp'\n"
                "with open(tmp, 'w', encoding='utf-8') as fh:\n"
                "    fh.write(str(os.getpid()))\n"
                "os.replace(tmp, path)\n"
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
                proc = args[0] if args else None
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    try:
                        if pid_file.is_file():
                            int(pid_file.read_text(encoding="utf-8").strip())
                            break
                    except (OSError, ValueError):
                        pass
                    if proc is not None and proc.poll() is not None:
                        raise AssertionError(f"child exited early ({proc.returncode}) before writing pid file")
                    time.sleep(0.02)
                else:
                    raise AssertionError("child did not write pid file before interrupt")
                raise KeyboardInterrupt

            with patch("math_runner.cli_runner._wait_group", side_effect=interrupted_wait):
                with self.assertRaises(KeyboardInterrupt):
                    run_cli(req, cfg)
            pid = int(pid_file.read_text(encoding="utf-8").strip())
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
