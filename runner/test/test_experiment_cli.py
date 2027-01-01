import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from omb_runner.experiments.adapters import ORDERS, PROJECT_KEY
from omb_runner.experiments.common import digest
from omb_runner.experiments.registry import Registry

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "bin/experiment-manager"
ARCHIVE = ROOT / "test/fixtures/experiments/finder.json"


def status_entrypoint(cli, home):
    # Journal intentionally ignores HOME. Patch only the test process's
    # directory lookup while running the actual checkout entry point.
    script = """
import runpy, sys
from pathlib import Path
from unittest.mock import patch
entry = Path(sys.argv.pop(1)).resolve()
directory = Path(sys.argv.pop(1)).resolve() / ".omb-experiments"
sys.path.insert(0, str(entry.parents[1] / "src"))
with patch("omb_runner.experiments.journal.local_directory", return_value=directory):
    runpy.run_path(str(entry), run_name="__main__")
"""
    return [sys.executable, "-B", "-c", script, str(cli), str(home)]


class ExperimentCLI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def invoke(self, *args, expected=0, extra_env=None, cli=CLI):
        env = {"HOME": str(self.root), "PATH": os.environ["PATH"]}
        if extra_env:
            env.update(extra_env)
        command = [str(cli)] if cli == CLI else [sys.executable, "-B", str(cli)]
        if args[0] == "status":
            command = status_entrypoint(cli, self.root)
        p = subprocess.run(
            [*command, *map(str, args)],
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

    def test_missing_optional_registry_version_only_blocks_versioned_reports(self):
        for directory in ("bin", "src", "experiments"):
            shutil.copytree(ROOT / directory, self.root / directory)
        cli = self.root / "bin/experiment-manager"
        # The merge test container mounts /tmp with noexec.
        cli.chmod(0o600)
        registry = self.root / "experiments/registry.json"
        definitions = json.loads(registry.read_bytes())
        control = next(row for row in definitions["entries"] if row["id"] == "review-control")
        control_report = self.root / "control.json"
        control_report.write_text(json.dumps(dict(
            schema_version=1, project=control["project"], id=control["id"],
            revision=control["revision"], version=control["version"],
            consecutive_window_complete=True, recovery_drill_passed=False, prs=[],
        )))
        reports = {"finder-ranking": ARCHIVE, "review-control": control_report}
        for key, report in reports.items():
            with self.subTest(key=key, version="present"):
                self.invoke("assess", "--id", key, "--report", report, cli=cli)
        for row in definitions["entries"]:
            if row["id"] in reports:
                del row["version"]
        registry.write_text(json.dumps(definitions))
        for key, report in reports.items():
            with self.subTest(key=key, version="missing"):
                self.invoke("status", "--id", key, cli=cli)
                response = self.invoke("assess", "--id", key, "--report", report, cli=cli, expected=2)
                self.assertEqual(response["error"], "a version is required to assess this report")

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
        payload = json.dumps(report, ensure_ascii=False)
        report_file.write_text(payload, encoding="utf-8")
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

        args = ("assess", "--id", "finder-ranking", "--report", report_file, "--as-of", "2026-12-26T00:00:00Z")
        for literal in ("1.00000000000000001", "-1e-400"):
            with self.subTest(auc=literal):
                report_file.write_text(payload.replace("0.625", literal), encoding="utf-8")
                obs = self.invoke(*args)["observation"]
                self.assertEqual(obs["issues"], ["invalid_comparison"])
                self.assertEqual(obs["counts"]["transitions"], 0)
        report_file.write_text(payload.replace('"schema_version": 1', '"schema_version": 1.00000000000000001'))
        self.invoke(*args, expected=2)

    def test_report_precision_controls_safety_and_fingerprint(self):
        entry = Registry.load().resolve("agent_machinery", "review-control")
        report = {key: entry[key] for key in ("project", "id", "revision", "version")}
        report.update(
            schema_version=1,
            consecutive_window_complete=True,
            prs=[
                {
                    "pr": 28,
                    "source": "live",
                    "complete": True,
                    "repaired_and_rechecked": False,
                    "prior_required": 0,
                    "prior_checked": 0,
                    "processing_ms": 10,
                    "unsafe_events": 0,
                    "extra_model_calls": 0,
                    "side_effects": 0,
                }
            ],
        )
        path = self.root / "control.json"
        args = ("assess", "--id", "review-control", "--report", path, "--as-of", "2026-12-26T00:00:00Z")
        observations = {}
        for number in ("0", "0.0", "1e-400", "10e-401", "1.000000000000000000000000000001e-400"):
            path.write_text(json.dumps(report).replace('"unsafe_events": 0', f'"unsafe_events": {number}'))
            observations[number] = self.invoke(*args)["observation"]
        self.assertEqual(observations["0"], observations["0.0"])
        self.assertIs(observations["0"]["unsafe"], False)
        tiny = observations["1e-400"]
        self.assertIsNone(tiny["unsafe"])
        self.assertIn("safety_unknown", tiny["issues"])
        self.assertEqual(tiny["counts"]["live_prs"], 0)
        self.assertEqual(tiny, observations["10e-401"])
        self.assertNotEqual(tiny["fingerprint"], observations["0"]["fingerprint"])
        self.assertNotEqual(tiny["fingerprint"], observations["1.000000000000000000000000000001e-400"]["fingerprint"])
