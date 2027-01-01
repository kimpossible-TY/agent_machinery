"""Check the boundary between the delivery coordinator and the trusted reviewer."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from omb_runner import deliver, trusted_review
from omb_runner.config import RunnerConfig


class TrustedReviewEnvironmentTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.host = self.root / "host.env"
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(self.root),
            "PATH": os.defpath,
            "OMB_HOST_ENV_FILE": str(self.host),
        }, clear=True))
        self.owner = self.enterContext(patch.object(trusted_review.pr_ownership, "current")).return_value
        self.owner.run_review.return_value = SimpleNamespace(returncode=0, stdout="{}")

    def invoke(self, config, *args):
        trusted_review._invoke(config, self.root, self.root, list(args))
        return self.owner.run_review.call_args.kwargs["env"]

    def test_worker_uses_resolved_limit_for_preview_review_and_resume_lookup(self):
        self.host.write_text("OMB_MAX_PARALLEL_VERIFIERS=4\n", encoding="utf-8")
        os.environ["OMB_MAX_PARALLEL_VERIFIERS"] = "2"
        config = RunnerConfig.from_env(state_dir=self.root)
        self.assertEqual(config.max_parallel_verifiers, 2)
        # The coordinator's validated value must survive later environment changes.
        os.environ["OMB_MAX_PARALLEL_VERIFIERS"] = "8"
        for args in (("review", "--preview-policy"), ("review",), ("status", "--run-id", "prior")):
            with self.subTest(args=args):
                env = self.invoke(config, *args)
                self.assertEqual(env.get("OMB_MAX_PARALLEL_VERIFIERS"), "2")
                with patch.dict(os.environ, env, clear=True):
                    self.assertEqual(RunnerConfig.from_env().max_parallel_verifiers, 2)

    def test_host_default_and_explicit_serial_limit(self):
        self.host.write_text("OMB_MAX_PARALLEL_VERIFIERS=3\n", encoding="utf-8")
        for overrides, expected in (({}, 3), ({"OMB_MAX_PARALLEL_VERIFIERS": "1"}, 1),
                                    ({"OMB_IGNORE_HOST_ENV": "1"}, 1)):
            with self.subTest(overrides=overrides), patch.dict(os.environ, overrides):
                config = RunnerConfig.from_env(state_dir=self.root)
                self.assertEqual(config.max_parallel_verifiers, expected)
                self.assertEqual(self.invoke(config, "review").get("OMB_MAX_PARALLEL_VERIFIERS"), str(expected))

    def test_test_sanitizer_and_worker_isolation_remain_in_force(self):
        stripped = ("GH_TOKEN", "GITHUB_TOKEN", "GIT_DIR", "PYTHONPATH", "OMB_VM_CAPACITY",
                    "OMB_RUNNER_GATE_TIMEOUT_SEC", "OMB_RUNNER_CLI_TIMEOUT_SEC",
                    "OMB_MAX_CONCURRENT_RUNS", "OMB_RUNNER_DB", "OMB_RUNNER_STATE_DIR")
        os.environ.update({key: "9" for key in stripped})
        os.environ["OMB_SERIALIZED_QUOTA_GROUPS"] = "fixture-group"
        config = RunnerConfig.from_env(state_dir=self.root)
        env = self.invoke(config, "review")
        self.assertFalse(set(stripped).intersection(env))
        self.assertEqual(env["OMB_SERIALIZED_QUOTA_GROUPS"], "fixture-group")
        self.assertEqual(config.max_parallel_verifiers, 1)
        self.assertEqual(env.get("OMB_MAX_PARALLEL_VERIFIERS"), "1")
        self.assertIsNone(deliver.sanitized_test_env_overrides(self.root)["OMB_MAX_PARALLEL_VERIFIERS"])
