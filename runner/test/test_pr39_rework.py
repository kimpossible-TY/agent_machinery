"""Regression tests for the PR #39 rework findings (all real code paths)."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from runner_test_case import IsolatedRunnerTestCase

from omb_runner.adapters.base import CliRequest
from omb_runner.adapters.opencode import (
    OpencodeAdapter,
    read_review_progress,
    read_verifier_output,
)
from omb_runner.cli_runner import run_cli
from omb_runner.config import RunnerConfig
from omb_runner.envelope import extract_session_id_from_obj
from omb_runner.opencode_stream import (
    is_child_line,
    worker_output,
)

WORKER = {"status": "completed", "changed_files": [], "commit_sha": None,
          "test_summary": "ok", "remaining_issues": [], "question": None}
VERIFIER = {"role": "docs-auditor", "verdict": "pass", "findings": [],
            "checked_sha": "a" * 40, "evidence": ["ok"], "unverified_items": [],
            "next_action": None}


def _stream(*events):
    return "".join((e if isinstance(e, str) else json.dumps(e)) + "\n" for e in events)


def _write_exec(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable} -B\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return str(path)


class Pr39ReworkRegressionTests(IsolatedRunnerTestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.start = {"type": "step_start", "sessionID": "parent"}
        self.report = dict(VERIFIER)
        self.worker = dict(WORKER)

    def _request(self, kind="verifier", **kwargs):
        return CliRequest(
            run_id="r", step_name="verify" if kind == "verifier" else "exec",
            repo_root=str(self.tmp), executor="opencode",
            model="opencode/test", effort=None, prompt="p",
            read_only=True, result_kind=kind, **kwargs,
        )

    def _run_stream(self, events, kind="verifier", **kwargs):
        body = "".join(f"print({json.dumps(event)!r})\n" for event in events)
        binary = _write_exec(self.tmp / f"mock-{kind}-{len(events)}", body)
        cfg = RunnerConfig(state_dir=self.tmp / "state", opencode_bin=binary,
                           block_on_critical_memory_pressure=False)
        return run_cli(self._request(kind, **kwargs), cfg)

    # 1. stale-verifier-report: error background_wait must invalidate a report.
    def test_error_background_wait_invalidates_current_report(self):
        text = dict(self.start, type="text", part={"messageID": "m", "text": json.dumps(self.report)})
        finish = dict(self.start, type="step_finish", part={"messageID": "m", "reason": "stop"})
        wait_err = dict(
            self.start, type="background_wait", is_error=True, message="429 parent quota",
            jobs=[{"kind": "subagent", "id": "child", "title": "review"}],
        )
        log = self.tmp / "log"
        log.write_text(_stream(self.start, text, finish, wait_err))
        progress = read_review_progress(log, final=True)
        self.assertFalse(progress.report_is_current)
        self.assertEqual(progress.waiting_jobs, {})
        self.assertIn("429", progress.provider_error or "")
        result = self._run_stream([self.start, text, finish, wait_err])
        self.assertNotEqual(result.status, "ok")
        self.assertIsNone(result.structured_output)

    # 2. error-channel-policy: step_finish.part errors can never certify, and a
    # completed part.text error envelope conflicts with structured_output.
    def test_step_finish_part_error_and_part_text_conflict_fail_closed(self):
        adapter = OpencodeAdapter()
        text = dict(self.start, type="text", part={"messageID": "m", "text": json.dumps(self.worker)})
        bad_finish = dict(
            self.start, type="step_finish",
            part={"messageID": "m", "reason": "stop", "is_error": True, "message": "429 boom"},
        )
        raw = _stream(self.start, text, bad_finish)
        self.assertIsNone(adapter.parse_output(self._request("worker"), raw, None)[1])
        log = self.tmp / "finish-error"
        log.write_text(raw)
        _, output, failure = worker_output(log)
        self.assertEqual(output, "")
        self.assertTrue(failure)
        vtext = dict(self.start, type="text", part={"messageID": "m", "text": json.dumps(self.report)})
        log.write_text(_stream(self.start, vtext, bad_finish))
        progress = read_review_progress(log, final=True)
        self.assertFalse(progress.report_is_current)
        self.assertIsNone(progress.report)
        self.assertIn("429", progress.provider_error or "")

        conflict = dict(
            self.start, type="text", structured_output=self.report,
            part={"messageID": "m", "text": json.dumps({"is_error": True, "message": "boom"})},
        )
        good_finish = dict(self.start, type="step_finish", part={"messageID": "m", "reason": "stop"})
        raw = _stream(self.start, conflict, good_finish)
        self.assertIsNone(adapter.parse_output(self._request(), raw, None)[1])
        log.write_text(raw)
        self.assertFalse(read_review_progress(log, final=True).report_is_current)
        result = self._run_stream([self.start, conflict, good_finish])
        self.assertNotEqual(result.status, "ok")
        self.assertIsNone(result.structured_output)

    # 3. same-message-fragments: fragments split across part ids assemble.
    def test_same_message_fragments_across_part_ids_assemble(self):
        adapter = OpencodeAdapter()
        for kind, payload, req in (
            ("worker", self.worker, self._request("worker")),
            ("verifier", self.report, self._request()),
        ):
            full = json.dumps(payload)
            mid = len(full) // 2
            first = dict(self.start, type="text",
                         part={"id": "p1", "messageID": "m", "text": full[:mid]})
            second = dict(self.start, type="text",
                          part={"id": "p2", "messageID": "m", "text": full[mid:]})
            finish = dict(self.start, type="step_finish", part={"messageID": "m", "reason": "stop"})
            raw = _stream(self.start, first, second, finish)
            self.assertEqual(adapter.parse_output(req, raw, None)[1], payload)
            log = self.tmp / f"frag-{kind}"
            log.write_text(raw)
            if kind == "worker":
                _, output, failure = worker_output(log)
                self.assertIsNone(failure)
                self.assertEqual(adapter.parse_output(req, output, None)[1], payload)
            else:
                self.assertEqual(read_review_progress(log, final=True).report, payload)

    # 4. verifier-size-limit: completed 9 MiB parent response is within 16 MiB.
    def test_verifier_accepts_completed_9mib_parent_response(self):
        large = dict(self.report, evidence=["x" * (9 * 1024 * 1024)])
        text = dict(self.start, type="text", part={"messageID": "m", "text": json.dumps(large)})
        finish = dict(self.start, type="step_finish", part={"messageID": "m", "reason": "stop"})
        log = self.tmp / "large.log"
        log.write_text(_stream(self.start, text, finish))
        progress, sid, structured = read_verifier_output(
            OpencodeAdapter(), self._request(), log, exit_code=0)
        self.assertEqual(sid, "parent")
        self.assertTrue(progress.report_is_current)
        self.assertEqual(structured, large)

    # 5. oversized-json-validation: malformed large records fail closed exactly
    # like malformed small records and never preserve a stale report.
    def test_oversized_corrupt_records_fail_closed_like_small_records(self):
        padding = b"z" * 600
        malformed = [
            b'{"sessionID":"child","type":"text","x":"' + padding + b'\\q"}',
            b'{"sessionID":"child","type":"text","x":"a\x01b' + padding + b'"}',
            b'{"sessionID":"child","type":"text","meta":{"a":1,},"pad":"' + padding + b'"}',
            b'{"sessionID":"child","type":"text","meta":{"a":},"pad":"' + padding + b'"}',
        ]
        valid = b'{"sessionID":"child","type":"text","pad":"' + padding + b'"}'
        self.assertTrue(is_child_line(valid, "parent"))
        for raw in malformed:
            with self.subTest(raw=raw[:50]):
                self.assertFalse(is_child_line(raw, "parent"))
                log = self.tmp / "bad-large.log"
                text = dict(self.start, type="text", part={"messageID": "m", "text": json.dumps(self.report)})
                finish = dict(self.start, type="step_finish", part={"messageID": "m", "reason": "stop"})
                log.write_bytes(_stream(self.start, text, finish).encode() + raw + b"\n")
                with patch("omb_runner.adapters.opencode.EGM_EVENT_LIMIT", 512):
                    progress = read_review_progress(log, final=True)
                self.assertFalse(progress.report_is_current)
                self.assertIsNone(progress.report)

    # 6. overflow-retry-state: skipping an unread gap preserves superseded keys,
    # so trailing pre-gap fragments cannot clear an earlier parent 429.
    def test_overflow_gap_skip_preserves_seen_keys_and_retry(self):
        retry = dict(self.start, type="retry", message="HTTP 429 quota")
        frag_a = dict(self.start, type="text", part={"messageID": "ma", "text": "a"})
        frag_b = dict(self.start, type="text", part={"messageID": "mb", "text": "b"})
        over = dict(self.start, type="text", part={"messageID": "mc", "text": "x" * 600})
        finish_a = dict(self.start, type="step_finish", part={"messageID": "ma", "reason": "stop"})
        filler = dict(self.start, type="text", sessionID="child",
                      part={"messageID": "z", "text": "y" * 100})
        events = [self.start, retry, frag_a, frag_b, over] + [filler] * 3000 + [frag_a, finish_a]
        log = self.tmp / "gap.log"
        log.write_text(_stream(*events))
        self.assertGreater(log.stat().st_size, 256 * 1024 + 1000)
        with patch("omb_runner.adapters.opencode.EGM_EVENT_LIMIT", 512):
            progress = read_review_progress(log, final=True)
        self.assertIn("429", progress.provider_error or "")
        self.assertIsNone(progress.report)
        # The same preservation holds across a non-JSON reset line.
        log.write_text(_stream(self.start, retry, frag_a, frag_b, "not-json", frag_a, finish_a))
        progress = read_review_progress(log, final=True)
        self.assertIn("429", progress.provider_error or "")
        self.assertIsNone(progress.report)

    # 7. completion-policy-divergence: resumed standalone text without finish is
    # rejected identically by direct parser, worker retainer, and run_cli.
    def test_resumed_standalone_text_requires_step_finish_everywhere(self):
        adapter = OpencodeAdapter()
        resumed = self._request(resume_session_id="parent")
        for event in (
            {"type": "text", "sessionID": "parent",
             "part": {"messageID": "m", "text": json.dumps(self.report)}},
            {"type": "text", "sessionID": "parent",
             "part": {"messageID": ["m"], "text": json.dumps(self.report)}},
        ):
            with self.subTest(event=event):
                raw = json.dumps(event)
                self.assertIsNone(adapter.parse_output(resumed, raw, None)[1])
                log = self.tmp / "resumed-lone"
                log.write_text(raw)
                parent, output, failure = worker_output(log, "parent")
                self.assertEqual((parent, output), ("parent", ""))
                self.assertTrue(failure)
        lone = {"type": "text", "sessionID": "parent",
                "part": {"messageID": "m", "text": json.dumps(self.report)}}
        result = self._run_stream([lone], resume_session_id="parent")
        self.assertEqual(result.status, "invalid_output")
        self.assertIsNone(result.structured_output)
        # A matching finish completes the same resumed stream.
        finish = {"type": "step_finish", "sessionID": "parent",
                  "part": {"messageID": "m", "reason": "stop"}}
        self.assertEqual(
            adapter.parse_output(resumed, _stream(lone, finish), None),
            ("parent", self.report),
        )

    # 8. timeout-session-loss: timed out first worker keeps step_start session.
    def test_timeout_worker_preserves_parent_session_from_log(self):
        binary = _write_exec(self.tmp / "hang-opencode", f"""
import json, sys, time
print(json.dumps({{"type": "step_start", "sessionID": "timeout-ses"}}), flush=True)
time.sleep(30)
""")
        cfg = RunnerConfig(state_dir=self.tmp / "state", opencode_bin=binary,
                           block_on_critical_memory_pressure=False)
        result = run_cli(self._request("worker", timeout_sec=1), cfg)
        self.assertEqual(result.status, "timed_out")
        self.assertEqual(result.session_id, "timeout-ses")

    # 9. retry-policy-duplication: both runners share the same retry parser.
    def test_retry_after_policy_matches_math_runner_and_vendored_copy(self):
        from omb_runner.provider_diagnostics import parse_retry_after_sec
        self.assertEqual(parse_retry_after_sec("429 Retry-After: 1500ms", now=1000), 2)
        root = Path(__file__).resolve().parents[2]
        runner_copy = root / "runner/src/omb_runner/provider_diagnostics.py"
        math_copy = root / "math-runner/src/math_runner/provider_diagnostics.py"
        if not math_copy.is_file():
            self.skipTest("standalone Runner checkout")
        self.assertEqual(runner_copy.read_bytes(), math_copy.read_bytes())
        with patch.object(sys, "path", [str(root / "math-runner/src"), *sys.path]):
            from math_runner.cli_runner import parse_retry_after_sec as math_parse
        self.assertEqual(math_parse("429 Retry-After: 1500ms", now=1000), 2)

    # 10. egm-completion-contract: normal exit requires session-export
    # completion notice before final response plus matching checked_sha; docs
    # state these rejection conditions.
    def test_egm_required_jobs_normal_exit_contract_and_docs(self):
        sha = "a" * 40
        report = dict(self.report, checked_sha=sha)
        child = "child-1"
        notice = {
            "type": "synthetic",
            "metadata": {"source": "subagent", "childID": child, "state": "completed"},
            "text": f'<background-result kind="subagent" sessionID="{child}" state="completed" description="check docs">'
                    "Checked docs.</background-result>",
        }
        assistant = {"id": "m", "type": "assistant"}
        events = [
            self.start,
            dict(self.start, type="tool_use", part={
                "tool": "subagent",
                "state": {"status": "completed", "input": {"description": "check docs"},
                          "metadata": {"metadata": {"sessionID": child}}},
            }),
            dict(self.start, type="text", part={"messageID": "m", "text": json.dumps(report)}),
            dict(self.start, type="step_finish", part={"messageID": "m", "reason": "stop"}),
        ]

        def run_egm(transcript, report_override=None, export_fail=False):
            export_body = (
                "raise SystemExit(1)"
                if export_fail
                else f"print({json.dumps(transcript)!r}); raise SystemExit(0)"
            )
            lines = []
            for event in events:
                if report_override is not None and event.get("type") == "text":
                    event = dict(event, part=dict(event.get("part", {}), text=json.dumps(report_override)))
                lines.append(f"print({json.dumps(event)!r})\n")
            event_lines = "".join(lines)
            binary = _write_exec(self.tmp / "egm-opencode", f"""
import sys
if len(sys.argv) > 1 and sys.argv[1] == "session":
    {export_body}
{event_lines}
""")
            cfg = RunnerConfig(state_dir=self.tmp / "egm-state", opencode_bin=binary,
                               block_on_critical_memory_pressure=False)
            req = self._request(
                egm_checked_sha=sha, egm_required_jobs=("check docs",), timeout_sec=5,
            )
            return run_cli(req, cfg)

        ok = run_egm({"info": {"id": "parent"}, "messages": [notice, assistant]})
        self.assertEqual(ok.status, "ok", ok)
        self.assertEqual(ok.structured_output, report)
        for label, kwargs in (
            ("after-final", {"transcript": {"info": {"id": "parent"},
                                            "messages": [assistant, notice]}}),
            ("sha-mismatch", {"transcript": {"info": {"id": "parent"},
                                             "messages": [notice, assistant]},
                              "report_override": dict(report, checked_sha="b" * 40)}),
            ("export-fail", {"transcript": {"info": {"id": "parent"},
                                            "messages": [notice, assistant]},
                             "export_fail": True}),
        ):
            with self.subTest(label=label):
                result = run_egm(**kwargs)
                self.assertEqual((result.status, result.error_detail),
                                 ("invalid_output", "egm_required_jobs_unverified"))

        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf-8")
        self.assertIn("egm_required_jobs_unverified", readme)
        self.assertIn("최종 부모 응답", readme)
        self.assertIn("checked_sha", readme)


if __name__ == "__main__":
    unittest.main()
