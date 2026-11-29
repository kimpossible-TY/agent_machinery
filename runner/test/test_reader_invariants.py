import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from test_repo_profiles_and_push_gate import _commit_file, _git, _init_git_repo
from omb_runner.config import RUNNER_ROOT


class ReaderInvariants(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name)
        self.base = _init_git_repo(self.repo)
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    def check(self, script, *args, ok):
        result = subprocess.run([sys.executable, "-B", RUNNER_ROOT / "scripts" / script, *args],
                                cwd=self.repo, capture_output=True, text=True)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return result.stderr

    def test_findings_require_evidence_and_recheck_resolved_rows(self):
        row = dict(id="S1", status="open", path="src/app.py", command="forbid-match", pattern="return 1")
        ledger = self.repo / ".omb/open-findings.json"
        ledger.parent.mkdir()
        def save():
            ledger.write_text(json.dumps({"findings": [row]}))
        save()
        self.assertIn("S1", self.check("check-findings.py", ok=False))
        row["status"] = "resolved"
        save()
        self.check("check-findings.py", ok=False)
        row["commit"] = self.base
        save()
        self.check("check-findings.py", ok=False)
        row["commit"] = _commit_file(self.repo, "src/app.py", "fixed")
        save()
        self.check("check-findings.py", ok=True)
        _commit_file(self.repo, ".omb/open-findings.json", ledger.read_text())
        _git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        ledger.write_text('{"findings":[]}')
        self.assertIn("removed", self.check("check-findings.py", ok=False))
