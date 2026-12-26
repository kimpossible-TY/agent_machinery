import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "bin/experiment-manager"
ARCHIVE = ROOT / "test/fixtures/experiments/finder.json"


class ExperimentCLI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def invoke(self, *args, expected=0):
        p = subprocess.run(
            [str(CLI), *map(str, args)],
            cwd=self.root,
            env={"HOME": str(self.root), "PATH": os.environ["PATH"]},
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
        for data in ("null", "{}", "not json", '{"rounds": [], "value": "secret-input"}'):
            source.write_text(data)
            msg = self.invoke("assess", "--id", "finder-ranking", "--report", source, expected=2)
            self.assertNotIn("secret", str(msg))
        source.write_text("null")
        self.invoke("inventory", "--profile", source, "--project", "lagrangian", expected=2)
