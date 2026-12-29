"""Regression: math-runner shares the provider failure policy with Runner."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from math_runner.adapters import CliRequest
from math_runner.cli_runner import parse_retry_after_sec, run_cli
from math_runner.config import MathRunnerConfig
from math_runner.provider_diagnostics import provider_failure

_RUNNER_MODULES = None


def _write_script(root: Path, name: str, *, exit_code: int, stdout: str = "",
                  stderr: str = "") -> Path:
    script = root / name
    script.write_text(
        f"#!{sys.executable} -B\n"
        "import sys\n"
        f"sys.stdout.write({stdout!r})\n"
        f"sys.stderr.write({stderr!r})\n"
        f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _load_runner_modules(root: Path):
    """Load the sibling Runner product without reading host/user configuration."""
    global _RUNNER_MODULES
    if _RUNNER_MODULES is not None:
        return _RUNNER_MODULES
    repo_root = Path(__file__).resolve().parents[2]
    runner_src = repo_root / "runner" / "src"
    if not (runner_src / "omb_runner" / "cli_runner.py").is_file():
        raise AssertionError(f"shipped Runner source missing: {runner_src}")
    if str(runner_src) not in sys.path:
        sys.path.insert(0, str(runner_src))
    home = root / "isolated-home"
    home.mkdir(exist_ok=True)
    with patch.dict(os.environ, {
        "HOME": str(home),
        "AGENT_MACHINERY_ROOT": str(repo_root),
        "OMB_IGNORE_HOST_ENV": "1",
    }):
        from omb_runner import cli_runner as runner_cli_runner
        from omb_runner.adapters import CliRequest as RunnerCliRequest
        from omb_runner.config import RunnerConfig
    _RUNNER_MODULES = (runner_cli_runner, RunnerCliRequest, RunnerConfig)
    return _RUNNER_MODULES


def _run_math(root: Path, script: Path, *, now: int = 1000):
    cfg = MathRunnerConfig(state_dir=root / "math-state", opencode_bin=str(script))
    return run_cli(
        CliRequest(
            run_id="r-math", step_name="exec", repo_root=str(root),
            executor="opencode", model="test/model", effort=None, prompt="hi",
            timeout_sec=5,
        ),
        cfg,
        now_fn=lambda: now,
    )


def _run_runner(root: Path, script: Path):
    runner_cli_runner, RunnerCliRequest, RunnerConfig = _load_runner_modules(root)
    cfg = RunnerConfig(
        state_dir=root / "runner-state",
        db_path=root / "runner-state" / "runner.sqlite3",
        opencode_bin=str(script),
        subprocess_nice=0,
        max_subprocess_rss_mb=0,
        block_on_critical_memory_pressure=False,
    )
    return runner_cli_runner.run_cli(
        RunnerCliRequest(
            run_id="r-runner", step_name="exec", repo_root=str(root),
            executor="opencode", model="test/model", effort=None, prompt="hi",
            timeout_sec=5,
        ),
        cfg,
    )


class ProviderRetryPolicyTests(unittest.TestCase):
    def test_shared_provider_failure_priority_and_false_positives(self):
        cases = (
            ("429 Retry-After: 1500ms", ("quota_429", "quota_or_rate_limit_detected", 2)),
            ("rate limit exceeded", ("quota_429", "quota_or_rate_limit_detected", None)),
            ("unauthorized: invalid_api_key", ("auth_error", "authentication_error_detected", None)),
            ("ECONNRESET", ("transient_error", "transient_transport_error", None)),
            ("502 Bad Gateway", ("transient_error", "transient_transport_error", None)),
            ("ECONNRESET unauthorized 429 Retry-After: 3s",
             ("quota_429", "quota_or_rate_limit_detected", 3)),
            ("ECONNRESET unauthorized", ("auth_error", "authentication_error_detected", None)),
            ("502", None),
            ("Service Unavailable", None),
            ("plain failure", None),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(provider_failure(text, now=1000), expected)

    def test_millisecond_retry_after_is_shared_canonical_policy(self):
        self.assertEqual(parse_retry_after_sec("429 Retry-After: 1500ms", now=1000), 2)

    def test_run_cli_reports_1500ms_as_two_seconds_not_minutes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = _write_script(
                root, "mock-opencode", exit_code=1,
                stderr="429 Too Many Requests: Retry-After: 1500ms\n",
            )
            res = _run_math(root, script)
            self.assertEqual(res.status, "quota_429")
            self.assertEqual(res.retry_after_sec, 2)

    def test_math_run_cli_delegates_classification_to_shared_provider_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = _write_script(
                root, "mock-opencode", exit_code=1,
                stderr="ECONNRESET\n",
            )
            with patch(
                "math_runner.cli_runner.provider_failure", wraps=provider_failure,
            ) as spy:
                res = _run_math(root, script)
            self.assertEqual(res.status, "nonzero_exit")
            self.assertEqual(res.error_detail, "cli_exited_1")
            spy.assert_called_once()
            self.assertEqual(spy.call_args.kwargs, {"now": 1000})
            self.assertIn("ECONNRESET", spy.call_args.args[0])

    def test_math_and_runner_run_cli_parity_and_product_differences(self):
        report = {
            "status": "completed",
            "changed_files": [],
            "commit_sha": None,
            "test_summary": "429 Retry-After: 99s unauthorized ECONNRESET",
            "remaining_issues": [],
            "question": None,
        }
        success_stream = "".join(
            json.dumps(event) + "\n"
            for event in (
                {"type": "step_start", "sessionID": "ses-ok"},
                {
                    "type": "text",
                    "sessionID": "ses-ok",
                    "part": {"messageID": "m", "text": json.dumps(report)},
                },
                {
                    "type": "step_finish",
                    "sessionID": "ses-ok",
                    "part": {"messageID": "m", "reason": "stop"},
                },
            )
        )
        quota = ("quota_429", "quota_or_rate_limit_detected", 2)
        quota_3 = ("quota_429", "quota_or_rate_limit_detected", 3)
        auth = ("auth_error", "authentication_error_detected", None)
        nonzero_1 = ("nonzero_exit", "cli_exited_1", None)
        cases = (
            ("success-json-evidence", 0, success_stream,
             "429 unauthorized ECONNRESET\n", ("ok", None, None), ("ok", None, None), True),
            ("plain-exit", 2, "", "plain crash\n",
             ("nonzero_exit", "cli_exited_2", None), ("nonzero_exit", "cli_exited_2", None), False),
            ("quota", 1, "", "Error 429 Too Many Requests: Retry-After: 1500ms\n",
             quota, quota, False),
            ("auth", 1, "", "Error: unauthorized - invalid_api_key\n",
             auth, auth, False),
            ("transient-product-difference", 1, "",
             "Transport: ECONNRESET: socket connection was closed unexpectedly\n",
             ("transient_error", "transient_transport_error", None), nonzero_1, False),
            ("quota-beats-auth-and-transient", 1, "",
             "ECONNRESET unauthorized 429 Retry-After: 3s\n", quota_3, quota_3, False),
            ("auth-beats-transient", 1, "", "ECONNRESET unauthorized\n",
             auth, auth, False),
            ("false-positive-bare-502", 1, "", "502\n", nonzero_1, nonzero_1, False),
            ("false-positive-5xx-phrase-without-code", 1, "",
             "Service Unavailable\n", nonzero_1, nonzero_1, False),
            ("coded-5xx-product-difference", 1, "", "502 Bad Gateway\n",
             ("transient_error", "transient_transport_error", None), nonzero_1, False),
            ("combined-stdout-stderr-priority", 1,
             '{"type":"error","message":"429 Retry-After: 4s"}\n', "unauthorized\n",
             ("quota_429", "quota_or_rate_limit_detected", 4),
             ("quota_429", "quota_or_rate_limit_detected", 4), False),
        )
        for label, exit_code, stdout, stderr, runner_expected, math_expected, is_success in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                script = _write_script(
                    root, f"mock-{label}", exit_code=exit_code,
                    stdout=stdout, stderr=stderr,
                )
                runner_res = _run_runner(root, script)
                math_res = _run_math(root, script)
                actual_runner = (
                    runner_res.status, runner_res.error_detail, runner_res.retry_after_sec,
                )
                actual_math = (
                    math_res.status, math_res.error_detail, math_res.retry_after_sec,
                )
                self.assertEqual(actual_runner, runner_expected)
                self.assertEqual(actual_math, math_expected)
                if is_success:
                    self.assertIsNotNone(runner_res.structured_output)
                    self.assertIsNotNone(math_res.structured_output)
                    self.assertIn("429 Retry-After: 99s", json.dumps(runner_res.structured_output))
                    self.assertIn("429 Retry-After: 99s", json.dumps(math_res.structured_output))

    def test_successful_exit_without_json_preserves_each_product_contract(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = _write_script(root, "mock-empty-success", exit_code=0)
            math_res = _run_math(root, script)
            self.assertEqual(math_res.status, "ok")
            self.assertEqual(math_res.error_detail, None)
            self.assertEqual(math_res.structured_output["summary"], "cli_exited_0")
            runner_res = _run_runner(root, script)
            self.assertEqual(runner_res.status, "invalid_output")
            self.assertIsNone(runner_res.structured_output)


if __name__ == "__main__":
    unittest.main()
