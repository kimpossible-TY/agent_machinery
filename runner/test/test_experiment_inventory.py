import subprocess
import tempfile
import unittest
from pathlib import Path

from omb_runner.experiments.inventory import inventory
from omb_runner.experiments.registry import Registry


class ExperimentInventory(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        self.reg = Registry.load()

    def test_new_and_removed_flags_and_version_change(self):
        source = self.root / "runner/src/omb_runner/review_shadow.py"
        source.parent.mkdir(parents=True)
        source.write_text(
            'VERSION = "v2"\nprint("OMB_FINDER_SHADOW")\n'
            'add_parser("shadow-new")\n# OMB_FAKE_SHADOW\nraise SystemExit()\n'
        )
        other = self.root / "runner/other.py"
        other.write_text('env["OMB_UNKNOWN_SHADOW"]\n')
        report = inventory(self.reg, self.root)
        self.assertEqual({e["marker"] for e in report["unregistered"]}, {"shadow-new", "OMB_UNKNOWN_SHADOW"})
        self.assertIn("finder-ranking", report["version_changed"])
        self.assertNotIn("finder-ranking", report["missing"])
        self.assertIn("observer-shadow", report["missing"])
        self.assertIn("ops-context", report["pending_source"])
        source.write_text('VERSION = "mix/ppr-cited-s-0.5@1"\n')
        self.assertIn("finder-ranking", inventory(self.reg, self.root)["missing"])

    def test_profile_is_project_scoped_and_scan_reports_gaps(self):
        (self.root / "broken.py").write_text("not valid!")
        (self.root / "link.py").symlink_to(self.root / "broken.py")
        profile = {"missing_ledger": "warn", "invariant_rules": [{"name": "new", "enforcement": "warn"}]}
        with self.assertRaises(ValueError):
            inventory(self.reg, self.root, profile=profile)
        report = inventory(self.reg, self.root, profile=profile, project="lagrangian")
        self.assertEqual(report["unscanned"], ["broken.py", "link.py"])
        self.assertEqual(report["profile"]["unregistered"], ["invariant_rules.new"])
        self.assertEqual(report["profile"]["matched"], ["missing_ledger"])
        self.assertEqual(len(report["profile"]["no_longer_warn"]), 7)
        self.assertIn(
            "missing_ledger",
            inventory(self.reg, self.root, profile=profile, project="another")["profile"]["unregistered"],
        )
