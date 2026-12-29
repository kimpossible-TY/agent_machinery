import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from omb_runner.experiments.adapters import ORDERS, PROJECT_KEY
from omb_runner.experiments.common import digest
from omb_runner.experiments.registry import Registry

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "bin/experiment-manager"
ARCHIVE = ROOT / "test/fixtures/experiments/finder.json"


class ExperimentCLI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def invoke(self, *args, expected=0, extra_env=None):
        env = {"HOME": str(self.root), "PATH": os.environ["PATH"]}
        if extra_env:
            env.update(extra_env)
        p = subprocess.run(
            [str(CLI), *map(str, args)],
            cwd=self.root,
            env=env,
            capture_output=True,
            check=False,
            text=True,
            timeout=15,
        )
        self.assertEqual(p.returncode, expected, p.stderr)
        data = json.loads(p.stderr if expected else p.stdout)
        self.assertIs(data["execution_authorized"], False)
        if not expected:
            self.assertIs(data["notifications_enabled"], False)
            self.assertIs(data["eligible_for_promotion"], False)
        return data

    def test_read_only_interface(self):
        self.assertEqual(self.invoke("list")["count"], 50)
        self.assertEqual(self.invoke("list", "--category", "named")["count"], 17)
        self.assertIsNone(self.invoke("status", "--id", "observer-shadow")["current_enabled"])
        self.invoke("status", "--id", "warn-missing-ledger", expected=2)
        before = ARCHIVE.stat().st_mtime_ns
        args = ("assess", "--id", "finder-ranking", "--as-of", "2026-12-26T00:00:00Z", "--report", ARCHIVE)
        first = self.invoke(*args)
        self.assertEqual(first, self.invoke(*args))
        self.assertEqual(first["observation"]["counts"]["transitions"], 0)
        self.assertIsNone(first["priority"])
        self.assertEqual(ARCHIVE.stat().st_mtime_ns, before)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_untrusted_input_not_echoed(self):
        source = self.root / "secret-path"
        for data in (
            "null",
            "{}",
            "not json",
            '{"rounds": [], "value": "secret-input"}',
            '{"a": 1, "a": 2, "secret": "secret-input"}',
            '{"rounds": [], "bad": NaN, "secret": "secret-input"}',
            '{"rounds": [], "bad": 1e999, "secret": "secret-input"}',
            '{"rounds": [], "bad": 1.7976931348623158e308, "secret": "secret-input"}',
        ):
            source.write_text(data, encoding="utf-8")
            msg = self.invoke("assess", "--id", "finder-ranking", "--report", source, expected=2)
            self.assertNotIn("secret", str(msg))
        link = self.root / "secret-link"
        link.symlink_to(source)
        msg = self.invoke("assess", "--id", "finder-ranking", "--report", link, expected=2)
        self.assertNotIn("secret", str(msg))

    def test_assess_finder_report_file_with_fractional_auc_and_ascii_stdout(self):
        reg = Registry.load()
        entry = reg.resolve("agent_machinery", "finder-ranking")
        report = {
            "schema_version": 1,
            "projection_failures": 0,
            "unlinked_deep_attempts": 0,
            "rounds": [
                {
                    "id": 1,
                    "previous_id": None,
                    "pr": 28,
                    "project_key": PROJECT_KEY,
                    "status": "complete",
                    "version": entry["version"],
                    "measurement_error": None,
                    "plan_status": "baseline",
                    "note": "한글 기준선",
                },
                {
                    "id": 2,
                    "previous_id": 1,
                    "pr": 28,
                    "project_key": PROJECT_KEY,
                    "status": "complete",
                    "version": entry["version"],
                    "measurement_error": None,
                    "plan_status": "ranked",
                    "note": "소수 AUC 비교",
                    "comparison": {
                        "anchors": 4,
                        "orders": {k: {"residual_anchors": 4, "residual_auc": 0.625} for k in ORDERS},
                    },
                },
            ],
        }
        report_file = self.root / "finder-reviews-v1.json"
        report_file.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
        expected_fp = digest([entry, reg.policy, report])
        expected_def = digest([entry, reg.policy])
        for io_encoding in ("ascii", "ascii:replace"):
            with self.subTest(io_encoding=io_encoding):
                data = self.invoke(
                    "assess",
                    "--id",
                    "finder-ranking",
                    "--as-of",
                    "2026-12-26T00:00:00Z",
                    "--report",
                    report_file,
                    extra_env={"PYTHONIOENCODING": io_encoding},
                )
                obs = data["observation"]
                self.assertEqual(obs["counts"]["transitions"], 1)
                self.assertEqual(obs["counts"]["residual_anchors"], 4)
                self.assertEqual(obs["metrics"]["residual_auc"], {k: 0.625 for k in ORDERS})
                self.assertEqual(obs["fingerprint"], expected_fp)
                self.assertEqual(obs["definition"], expected_def)
                self.assertEqual(obs["issues"], [])
                self.assertTrue(obs["target_reached"])
                self.assertEqual(data["next_action"], entry["next_action"])
