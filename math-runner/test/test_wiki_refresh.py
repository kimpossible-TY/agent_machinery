"""Exercise the CLI stages and their file-write boundary."""
from contextlib import redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from math_runner.adapters import CliResult
from math_runner.cli import main


class WikiRefreshTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "book"
        self.state = Path(temp.name) / "state"
        self.wiki = self.root / "rules/math-wiki.json"
        self.wiki.parent.mkdir(parents=True)
        self.source = self.root / "main.typ"
        self.old = {
            "source": "main.typ", "label": "stationary", "statement": "#theorem[Old.]",
            "assumptions": ["Differentiability"], "conclusion": "Stationarity",
            "aliases": ["first variation"],
        }
        self.statement = "#theorem[New.]"
        self.source.write_text(self.statement + " <stationary>\n")
        self.wiki.write_text(json.dumps([self.old]))
        self.update = {
            "label": "stationary", "assumptions": ["Continuous differentiability"],
            "conclusion": "Stationarity",
        }
        self.calls = []

    def invoke(self, command, *args):
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            rc = main([
                "wiki", "--state-dir", str(self.state), command, "--repo-root",
                str(self.root), "--json", *args,
            ])
        return rc, json.loads(stdout.getvalue())

    def linter(self, argv, *, timeout_sec, stdin_text):
        self.assertEqual(argv[1], "wiki-inspect")
        report = {
            "wiki_sha256": hashlib.sha256(self.wiki.read_bytes()).hexdigest(),
            "source_sha256": {"main.typ": hashlib.sha256(self.source.read_bytes()).hexdigest()},
            "cards": json.loads(self.wiki.read_text()), "changes": [],
        }
        if stdin_text is not None:
            [candidate] = json.loads(stdin_text)
            self.assertEqual(candidate["statement"], self.statement)
            self.assertEqual(candidate["aliases"], self.old["aliases"])
            return 0, {"card_count": 1}, "", ""
        if report["cards"][0]["statement"] != self.statement:
            report["changes"] = [{
                "label": "stationary", "source": "main.typ", "statement": self.statement,
            }]
        return 0, report, "", ""

    def agent(self, request, config):
        self.assertTrue(request.read_only)
        self.assertNotEqual(request.repo_root, str(self.root))
        self.calls.append(request.step_name)
        if request.step_name == "draft":
            output = {"status": "completed", "wiki_updates": [self.update]}
        else:
            output = {"status": "completed", "summary": "The updated card matches the statement."}
        return CliResult("ok", 0, None, output, "", "", None, None)

    def test_propose_apply_and_retry(self):
        with patch("math_runner.wiki._run_json_command", side_effect=self.linter),                 patch("math_runner.wiki.run_cli", side_effect=self.agent):
            self.assertEqual(self.invoke("status")[1]["status"], "changes")
            self.assertFalse(self.calls)
            rc, proposal = self.invoke("propose")
            self.assertEqual(rc, 0, proposal)
            self.assertEqual(self.calls, ["draft", "review"])
            self.assertIn("+", proposal["diff"])
            self.assertEqual(json.loads(self.wiki.read_text()), [self.old])
            proposal_id = proposal["proposal_id"]
            self.assertEqual(self.invoke("apply", proposal_id)[1]["status"], "applied")
            self.assertEqual(json.loads(self.wiki.read_text())[0]["assumptions"], self.update["assumptions"])
            self.assertEqual(self.invoke("status")[1]["status"], "up_to_date")
            self.assertEqual(self.invoke("propose")[1]["status"], "up_to_date")
            self.assertEqual(self.calls, ["draft", "review"])
            self.assertEqual(self.invoke("apply", proposal_id)[0], 2)

    def test_refuses_changed_source_or_proposal(self):
        with patch("math_runner.wiki._run_json_command", side_effect=self.linter),                 patch("math_runner.wiki.run_cli", side_effect=self.agent):
            rc, proposal = self.invoke("propose")
            self.assertEqual(rc, 0, proposal)
            proposal_id = proposal["proposal_id"]
            self.source.write_text(self.statement + " <stationary>\n// Changed after review\n")
            rc, result = self.invoke("apply", proposal_id)
            self.assertEqual(rc, 2)
            self.assertIn("source changed", result["error"])
            path = Path(proposal["proposal_file"])
            path.write_text(path.read_text() + "\n")
            rc, result = self.invoke("apply", proposal_id)
            self.assertEqual(rc, 2)
            self.assertIn("modified after review", result["error"])
            self.assertEqual(json.loads(self.wiki.read_text()), [self.old])

    def test_rejected_review_never_creates_an_applicable_proposal(self):
        def reject(request, config):
            if request.step_name == "review":
                return CliResult("blocked", 0, None, {"summary": "Unsupported premise."},
                                 "", "", None, None)
            return self.agent(request, config)

        with patch("math_runner.wiki._run_json_command", side_effect=self.linter),                 patch("math_runner.wiki.run_cli", side_effect=reject):
            rc, result = self.invoke("propose")
        self.assertEqual(rc, 2)
        self.assertIn("Unsupported premise", result["error"])
        self.assertFalse(list(self.state.glob("wiki/*/proposal.json")))
        self.assertEqual(json.loads(self.wiki.read_text()), [self.old])
