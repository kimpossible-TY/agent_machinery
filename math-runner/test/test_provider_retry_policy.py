"""Regression: math-runner shares the provider Retry-After policy with Runner."""
from pathlib import Path
import sys
import tempfile
import unittest

from math_runner.adapters import CliRequest
from math_runner.cli_runner import parse_retry_after_sec, run_cli
from math_runner.config import MathRunnerConfig


class ProviderRetryPolicyTests(unittest.TestCase):
    def test_millisecond_retry_after_is_shared_canonical_policy(self):
        self.assertEqual(parse_retry_after_sec("429 Retry-After: 1500ms", now=1000), 2)

    def test_run_cli_reports_1500ms_as_two_seconds_not_minutes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "mock-opencode"
            script.write_text(
                f"#!{sys.executable} -B\n"
                "import sys\n"
                "sys.stderr.write('429 Too Many Requests: Retry-After: 1500ms\\n')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
            cfg = MathRunnerConfig(state_dir=root / "state", opencode_bin=str(script))
            res = run_cli(
                CliRequest(run_id="r", step_name="exec", repo_root=str(root),
                           executor="opencode", model="test/model", effort=None, prompt="hi",
                           timeout_sec=5),
                cfg,
                now_fn=lambda: 1000,
            )
            self.assertEqual(res.status, "quota_429")
            self.assertEqual(res.retry_after_sec, 2)


if __name__ == "__main__":
    unittest.main()
