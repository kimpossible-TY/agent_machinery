"""Contract checks at all three command boundaries. No provider, Docker or remote push."""
from itertools import product
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from omb_runner import deliver, integrations, state_machine, test_evidence, verifiers
from omb_runner.adapters.base import CliResult
from omb_runner.config import RunnerConfig
from test_code_tester import _init_git_repo

COMMAND = "python3 -m unittest test_app"
REPLIES = {
    "passed": ({"status": "ok", "result": {"test_status": "passed"}}, ""),
    "failed": ({"status": "ok", "result": {"test_status": "failed"}}, ""),
    "unverified": ({"status": "ok", "result": {"test_status": "unverified"}}, ""),
    "rejected": ({"status": "error", "result": {"test_status": "passed"}}, ""),
    "absent": (None, ""),
    "invalidJson": (None, "{"),
    "noResult": ({"status": "ok"}, ""),
    "badResult": ({"status": "ok", "result": ["passed"]}, ""),
}


def required_cases():
    # Independent of production normalization and of the Lean generator.
    for cmd_ok, timed_out, tool_ok, kind in product((False, True), (False, True),
                                                   (False, True), REPLIES):
        yield (cmd_ok, timed_out, tool_ok, kind), (cmd_ok and not timed_out and tool_ok and kind == "passed")


class RequiredLogContract(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.config = RunnerConfig(state_dir=self.root / "state", db_path=self.root / "db",
                                   omb_common_bin=str(Path(__file__).resolve().parents[2] /
                                                      "common-tools/bin/omb-common"))

    def test_normalization_and_decision(self):
        cases = dict(required_cases())
        self.assertEqual(len(cases), 64)
        for (cmd, timeout, tool, kind), expected in cases.items():
            report = test_evidence.classify(*REPLIES[kind])
            self.assertEqual(report.value, kind)
            self.assertIs(test_evidence.accepts(cmd, timeout, tool, report), expected)
        for bad in (None, 0, True, [], {}, {"test_status": []}, {"test_status": "PASS"}):
            payload = {"status": "ok", "result": bad}
            self.assertIs(test_evidence.classify(payload), test_evidence.Report.BAD_RESULT)

    def test_log_parser_with_unittest_output(self):
        path = self.root / "tests.log"
        for text, expected in [
            ("Ran 1 test in 0.1s\n\nOK\n", True),
            ("Ran 0 tests in 0.1s\n\nOK\n", False),
            ("Ran 2 tests in 0.1s\n\nOK (skipped=2)\n", False),
            ("Ran 1 test in 0.1s\n", False),
            ("Ran 1 test in 0.1s\n\nFAILED (errors=1)\n", False),
        ]:
            path.write_text(text)
            result = integrations.check_required_log(self.config, path, 0, False, fmt="unittest")
            self.assertIs(result.passed, expected, text)

    def _gate(self, run, commands):
        _, failures = state_machine._run_plan_commands(None, self.config, run, {}, commands, "test", now_fn=lambda: 1)
        return [f["gate"] for f in failures]

    def _isolated(self, run, commands):
        ctx = {"task_snapshot": {"goal": "test", "acceptance": [], "write_paths": ["."]},
               "review_base_sha": run["base_sha"]}
        output = {"verdict": "pass", "findings": [], "checked_sha": run["current_sha"],
                  "evidence": [], "unverified_items": []}
        verifier = {"role": "code-tester", "test_commands": commands, "test_paths": ["test/**"]}
        profile = dict(id="test", executor="codex", model="mock", quota_group="test")
        with patch.object(verifiers, "run_cli", return_value=CliResult("ok", 0, None, output, "", "", None, None)):
            verifiers._run_code_test_isolated(
                None, self.config, {**run, "context": ctx}, ctx, verifier,
                pick_candidate_fn=lambda *_: profile, next_attempt_fn=lambda *_: 1, now_fn=lambda: 1,
            )
        report = ctx["verification_results"]["code-tester"]
        if report["verdict"] == "unverified":
            self.assertTrue(any("log_unverified" in s for s in report["unverified_items"]), report)
            return ["test_log"] * len(report["unverified_items"])
        if report["verdict"] == "fail":
            return ["verification"] * len(report["findings"])
        self.assertEqual(report["verdict"], "pass")
        return []

    def _prepush(self, run, commands):
        ctx = {
            "deliver_branch_worktree": str(self.branch), "deliver_objects_dir": str(self.repo / ".git"),
            "deliver_current_head_sha": run["base_sha"], "last_worker_result": {"status": "completed"},
            "deliver_origin_url": "https://github.com/owner/demo.git", "deliver_head_ref": "feature",
            "deliver_repository": "owner/demo", "deliver_pr": 14, "deliver_base_ref": "main",
            "verification_policy": {"version": 1, "merge_review_profile": "reviewer", "stages": {
                "slice": {"test_commands": commands}, "pr": {}, "merge": {"test_commands": commands},
            }},
        }
        with patch.object(deliver, "_push_commit_to_pr_branch") as push:
            result = deliver.finalize_and_push_fix(None, self.config, {**run, "context": ctx}, ctx)
        if result["status"] == "pushed":
            push.assert_called_once()
            return []
        push.assert_not_called()
        self.assertEqual(result["status"], "fix_failed", result)
        return [f["gate"] for f in result["failures"]]

    def test_callers_preserve_exit_failure_and_require_structured_success(self):
        self.repo = self.root / "source"
        sha = _init_git_repo(self.repo)
        run = dict(run_id="pilot", task_id="logs", repo_root=str(self.repo), base_sha=sha,
                   current_sha=sha, authorized=True, retry_count=1)
        self.branch = deliver.ensure_branch_worktree(self.config.state_dir, "pilot", self.repo / ".git", sha)
        (self.branch / "fix.py").write_text("fixed = True\n")
        for args in (("add", "fix.py"), ("commit", "-qm", "fix")):
            subprocess.run(["git", *args], cwd=self.branch, check=True)
        (self.config.state_dir / "runs/pilot/logs").mkdir(parents=True)

        # One checkout per expected outcome. Give each vector a unique command and log path.
        groups = {"verification": {}, "test_log": {}, "pass": {}}
        for i, (key, accepted) in enumerate(required_cases()):
            cmd_ok, timeout, _, _ = key
            expected = "pass" if accepted else "test_log" if cmd_ok and not timeout else "verification"
            groups[expected][f"{COMMAND}.case_{i}"] = key
        groups["pass"]["git diff --check"] = (True, False, False, "absent")

        for expected, batch in groups.items():
            for caller in (self._gate, self._prepush, self._isolated):
                ran, checked, paths = [], [], {}

                def execute(command, *, log_path, **_):
                    ran.append(command)
                    paths[str(log_path)] = command
                    log_path.write_text("test output")
                    ok, timeout, _, _ = batch[command]
                    return int(not ok), timeout

                def tool(_config, path, rc, *, fmt):
                    self.assertEqual((rc, fmt), (0, "unittest"))
                    command = paths[path]
                    checked.append(command)
                    _, _, ok, kind = batch[command]
                    return int(not ok), *REPLIES[kind]

                with self.subTest(caller=caller.__name__, outcome=expected), \
                        patch.object(integrations, "run_verification_command", side_effect=execute), \
                        patch.object(deliver, "run_candidate_test", side_effect=execute), \
                        patch.object(integrations, "test_log", side_effect=tool):
                    failures = caller(run, list(batch))
                    self.assertEqual(failures, [] if expected == "pass" else [expected] * len(batch))
                    self.assertCountEqual(ran, batch.keys())
                    self.assertEqual(len(paths), len(batch))
                    self.assertCountEqual(checked, [cmd for cmd, (ok, to, _, _) in batch.items()
                                                    if ok and not to and cmd.startswith(COMMAND)])
