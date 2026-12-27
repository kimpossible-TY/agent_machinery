import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

from omb_runner import dashboard


class QualityDashboardTests(IsolatedRunnerTestCase):
    def test_read_only_optional_trend_and_malformed_report(self):
        with TemporaryDirectory() as d:
            path = Path(d) / "report"
            with patch.dict(os.environ, OMB_DECISION_REPORT=str(path)):
                self.assertIsNone(dashboard._quality_line())
                row = {"baseline": .5, "candidate": .7, "n": 100}
                report = {"schema_version": 1, "fixed_trends": {"selector/fixture": [row, row]}}
                path.write_text(json.dumps(report))
                snapshot = {"observed_at": 100, "db_exists": False,
                            "counts": dict(active=0, paused=0, done=0, blocked=0)}
                view = "\n".join(dashboard.render_list_lines(snapshot))
                self.assertIn("FIXTURE", view)
                self.assertIn("50% → 50%", view)
                self.assertIn("70% → 70%", view)
                report["fixed_trends"]["selector/shadow"] = [row]
                report["latest"] = {"selector/shadow": {"independent": True}}
                path.write_text(json.dumps(report))
                self.assertIn("SHADOW", dashboard._quality_line())
                for bad in ("{}", "oops", json.dumps(report).replace("0.7", "true")):
                    path.write_text(bad)
                    self.assertIsNone(dashboard._quality_line())
                path.unlink()
                path.symlink_to(Path(d))
                self.assertIsNone(dashboard._quality_line())
