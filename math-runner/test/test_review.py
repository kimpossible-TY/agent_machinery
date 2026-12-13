"""The review passthrough cannot enter the authoring loop or apply a wiki."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from math_runner.cli import main


class ReviewTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / "no-state"
        self.args = ["--state-dir", str(self.state)]

    def invoke(self, args, *, rc=0, body='{"status":"preview"}', exc=None):
        stdout = io.StringIO()
        with patch.dict("os.environ", {"MATH_RUNNER_MATH_LINTER_BIN": "/tool with spaces"}), \
                patch("math_runner.cli.subprocess.run", side_effect=exc,
                      return_value=subprocess.CompletedProcess([], rc, body, "")) as run, \
                redirect_stdout(stdout), redirect_stderr(io.StringIO()):
            code = main(self.args + args)
        run.assert_called_once()
        self.assertFalse(run.call_args.kwargs.get("shell"))
        self.assertFalse(self.state.exists())
        return code, run.call_args.args[0], stdout.getvalue()

    def test_options_are_forwarded_without_implicit_live(self):
        args = ["review", "compare", "a b.typ", "c.typ", "--check", "style", "--seed", "123", "--json"]
        code, cmd, body = self.invoke(args)
        self.assertEqual((code, cmd), (0, ["/tool with spaces", *args]))
        self.assertEqual(json.loads(body)["status"], "preview")
        self.assertNotIn("--live", cmd)

    def test_alias_and_only_requested_flags(self):
        options = ["--repo-root", "draft", "--baseline", "old.json", "--live", "--max-calls", "1"]
        _, cmd, _ = self.invoke(["wiki", "impact", *options])
        self.assertEqual(cmd, ["/tool with spaces", "review", "impact", *options])

    def test_exit_code_and_partial_report_preserved(self):
        args = ["review", "read", "chapter.typ", "--json"]
        code, _, body = self.invoke(args, rc=2, body='{"status":"incomplete","call_count":1}')
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(body), {"status": "incomplete", "call_count": 1})

    def test_help_and_failures_do_not_write_state(self):
        code, cmd, _ = self.invoke(["review", "read", "--help"], body="Help")
        self.assertEqual((code, cmd[-2:]), (0, ["read", "--help"]))
        for exc in (FileNotFoundError("secret"), subprocess.TimeoutExpired("secret", 10)):
            code, _, body = self.invoke(["review", "calibrate-style", "--json"], exc=exc)
            self.assertEqual(code, 2)
            self.assertEqual(json.loads(body)["status"], "error")
            self.assertNotIn("secret", body)

    def test_wiki_state_options_are_parsed_before_impact_forwarding(self):
        tail = ["--repo-root", "book", "--json"]
        code, cmd, _ = self.invoke(["wiki", "--state-dir", str(self.state), "--db=test.db", "impact", *tail])
        self.assertEqual((code, cmd), (0, ["/tool with spaces", "review", "impact", *tail]))
        _, cmd, _ = self.invoke(["review", "--help"], body="Help")
        self.assertEqual(cmd[1:], ["review", "--help"])

    def test_invalid_runner_arguments_never_launch_review(self):
        with patch("math_runner.cli.subprocess.run") as run, redirect_stdout(io.StringIO()):
            for prefix in ([], ["wiki"]):
                self.assertEqual(main([*prefix, "--state-dir", "--db", "review", "read", "file", "--json"]), 2)
            run.assert_not_called()
