"""Merge-gate regressions for OpenCode completion and EGM evidence."""
from fnmatch import fnmatchcase
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

from runner_test_case import IsolatedRunnerTestCase

from omb_runner.adapters.base import CliRequest
from omb_runner.adapters.opencode import OpencodeAdapter, read_review_progress
from omb_runner.cli_runner import run_cli
from omb_runner.config import RunnerConfig
from omb_runner.opencode_stream import worker_output
import test_opencode_message_contract as message_contract
from test_pr39_rework import VERIFIER, WORKER, _stream, _write_exec


def load_tests(loader, tests, pattern):
    # Targeted policy discovery needs the entire contract. Full discovery
    # already includes the same file, so do not execute those cases twice.
    if pattern is None or not fnmatchcase(Path(message_contract.__file__).name, pattern):
        tests.addTests(loader.loadTestsFromModule(message_contract))
    return tests


def _event(kind, **fields):
    return {"type": kind, "sessionID": "parent", **fields}


START = _event("step_start")
FINISH = _event("step_finish", part={"messageID": "m", "reason": "stop"})


def _result_event(kind, result, **part):
    return _event(kind, structured_output=result, part={"messageID": "m", **part})


class OpenCodeCompletionPolicyTests(IsolatedRunnerTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = self.root / "events.jsonl"

    def request(self, kind="verifier", **kwargs):
        return CliRequest(
            run_id="r", step_name="verify", repo_root=str(self.root),
            executor="opencode", model="opencode/test", effort=None,
            prompt="test", result_kind=kind, **kwargs,
        )

    def assert_completion(self, events, kind, expected, *, encode=_stream):
        raw = encode(*events)
        self.log.write_text(raw, encoding="utf-8")
        adapter = OpencodeAdapter()
        req = self.request(kind)
        parent, retained, failure = worker_output(self.log)
        checks = {
            "direct": adapter.parse_output(req, raw, None)[1],
            "worker replay": adapter.parse_output(req, retained, None)[1],
        }
        if kind == "verifier":
            progress = read_review_progress(self.log, final=True)
            checks["verifier snapshot"] = progress.report if progress.report_is_current else None
        if expected is not None:
            self.assertEqual(parent, "parent")
            self.assertIsNone(failure)
        for path, actual in checks.items():
            with self.subTest(path=path):
                self.assertEqual(actual, expected)

    def test_escaped_and_fragmented_part_errors_veto_structured_output(self):
        escaped = r'{"is_\u0065rror":true,"message":"request failed"}'
        for kind, result in (("worker", WORKER), ("verifier", VERIFIER)):
            for fragments in ((escaped,), (escaped[:8], escaped[8:])):
                split = [_event("text", part={"messageID": "m", "id": str(i), "text": piece})
                         for i, piece in enumerate(fragments)]
                payload = _result_event("text", result)
                for events in ([payload, *split], [*split, payload]):
                    with self.subTest(kind=kind, splits=len(fragments), first=events[0]):
                        self.assert_completion([START, *events, FINISH], kind, None)

    def test_finish_result_errors_in_both_envelope_locations(self):
        body = _result_event("text", VERIFIER)
        error = {"status": "error", "message": "request failed"}
        for value in (error, json.dumps(error)):
            for finish in (dict(FINISH, result=value),
                           dict(FINISH, part=dict(FINISH["part"], result=value))):
                with self.subTest(finish=finish):
                    self.assert_completion([START, body, finish], "verifier", None)

    def test_parentless_typed_text_requires_completion(self):
        body = {"type": "text", "part": {"messageID": None}, "structured_output": VERIFIER}
        self.assert_completion([body], "verifier", None)
        body = dict(body, part={"messageID": "m"})
        self.assert_completion([body], "verifier", None)
        self.assert_completion([{"type": "text", "part": {"text": json.dumps(VERIFIER)}}], "verifier", None)

    def test_sessionless_step_start_keeps_parent_framing(self):
        events = [START, {"type": "step_start"}, _result_event("text", VERIFIER), FINISH]
        self.assert_completion(events, "verifier", VERIFIER)

    def test_response_and_message_history_are_byte_bounded(self):
        limit = 1024
        body = _result_event("text", VERIFIER)
        with patch("omb_runner.opencode_stream.MAX_PARSE_STDOUT_BYTES", limit), \
                patch("omb_runner.adapters.opencode.EGM_EVENT_LIMIT", limit):
            switches = [_event("text", part={"messageID": str(i) + "x" * 300, "text": "draft"})
                        for i in range(5)]
            self.assert_completion([START, *switches, body, FINISH], "verifier", None)
            self.assert_completion([START, *switches, START, body, FINISH], "verifier", VERIFIER)

            def unicode_stream(*events):
                return "".join(json.dumps(event, ensure_ascii=False) + "\n" for event in events)

            response = [_event("text", part={"messageID": "m", "text": "한" * 240}), body]
            self.assertTrue(all(len(unicode_stream(event).encode("utf-8")) < limit for event in response))
            self.assertGreater(len(unicode_stream(*response).encode("utf-8")), limit)
            self.assert_completion([START, *response, FINISH], "verifier", None, encode=unicode_stream)
            response[0]["part"]["text"] = "한" * 20
            self.assert_completion([START, *response, FINISH], "verifier", VERIFIER, encode=unicode_stream)

    def test_numbered_prose_before_report_is_not_an_array(self):
        report = json.dumps(VERIFIER)
        for label in ("1.", "2:", "-3."):
            text = f"Checked [{label} {{path}}]\n{report}"
            self.assert_completion([START, _event("text", part={"messageID": "m", "text": text}), FINISH],
                                   "verifier", VERIFIER)
        for text in (f"[01, {report}]", f"[1. {report}]", f"[1. }} {report}]"):
            self.assert_completion([START, _event("text", part={"messageID": "m", "text": text}), FINISH],
                                   "verifier", None)

    def test_required_jobs_need_parent_launch_and_exact_notice_before_exported_answer(self):
        launch = _event("tool_use", part={
            "tool": "subagent", "state": {"status": "completed", "input": {"description": "check docs"},
                                         "metadata": {"metadata": {"sessionID": "child"}}}})
        prefix = '<background-result kind="subagent" sessionID="child" state="completed"'
        marker = self.root / "export-called"
        for label, event, description, body, finish, expected_status, exported in (
            ("valid", launch, ' description="check docs"', _result_event("text", VERIFIER), FINISH, "ok", True),
            ("no-parent", {k: v for k, v in launch.items() if k != "sessionID"},
             ' description="check docs"', _result_event("text", VERIFIER), FINISH, "invalid_output", False),
            ("error-launch", dict(launch, is_error=True), ' description="check docs"',
             _result_event("text", VERIFIER), FINISH, "invalid_output", False),
            ("error-launch-part", dict(launch, part=dict(launch["part"], is_error=True)),
             ' description="check docs"', _result_event("text", VERIFIER), FINISH, "invalid_output", False),
            ("no-description", launch, "", _result_event("text", VERIFIER), FINISH, "invalid_output", True),
            ("wrong-description", launch, ' description="different job"',
             _result_event("text", VERIFIER), FINISH, "invalid_output", True),
            ("wrong-sha", launch, ' description="check docs"',
             _result_event("text", dict(VERIFIER, checked_sha="wrong")), FINISH, "invalid_output", False),
            ("missing-message-id", launch, ' description="check docs"',
             _event("text", structured_output=VERIFIER), _event("step_finish", part={"reason": "stop"}),
             "invalid_output", False),
        ):
            with self.subTest(label=label):
                marker.unlink(missing_ok=True)
                notice = {"type": "synthetic", "metadata": {"source": "subagent", "childID": "child",
                                                            "state": "completed"},
                          "text": prefix + description + ">Evidence.</background-result>"}
                transcript = {"info": {"id": "parent"}, "messages": [notice, {"id": "m", "type": "assistant"}]}
                lines = _stream(START, event, body, finish)
                binary = _write_exec(self.root / "opencode", f"""
import sys
from pathlib import Path
if sys.argv[1] == "session":
    Path({str(marker)!r}).touch()
    print({json.dumps(transcript)!r})
else:
    print({lines!r}, end="")
""")
                config = RunnerConfig(state_dir=self.root / "state", opencode_bin=binary,
                                      block_on_critical_memory_pressure=False)
                result = run_cli(self.request(egm_checked_sha=VERIFIER["checked_sha"],
                                              egm_required_jobs=("check docs",), timeout_sec=5), config)
                self.assertEqual(result.status, expected_status)
                if expected_status == "invalid_output":
                    self.assertEqual(result.error_detail, "egm_required_jobs_unverified")
                self.assertEqual(marker.exists(), exported)
