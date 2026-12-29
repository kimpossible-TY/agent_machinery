"""OpenCode protocol counterexamples and cross-entry-point laws."""
from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from omb_runner.adapters.base import CliRequest
from omb_runner.adapters.opencode import OpencodeAdapter, read_review_progress
from omb_runner.cli_runner import run_cli
from omb_runner.config import RunnerConfig
from omb_runner.opencode_stream import OpenCodeStreamReducer, decode_event_line, is_child_line, worker_output
from runner_test_case import IsolatedRunnerTestCase

WORKER = dict(status="completed", changed_files=[], commit_sha=None,
              test_summary="done", remaining_issues=[], question=None)
VERIFIER = dict(role="code-reviewer", verdict="pass", findings=[],
                checked_sha="a" * 40, evidence=[], unverified_items=[], next_action=None)
RESULTS = {"worker": WORKER, "verifier": VERIFIER}
QUOTA = "HTTP 429 Retry-After: 15"
BROKEN_ERROR = '{"is_error":true,"message":"' + QUOTA


def event(kind, sid="parent", **fields):
    return {"type": kind, **({"sessionID": sid} if sid else {}), **fields}


def fragment(text, mid="m", sid="parent", **fields):
    return event("text", sid, part={"messageID": mid, "text": text}, **fields)


def stop(mid="m", sid="parent", **fields):
    return event("step_finish", sid, part={"messageID": mid, "reason": "stop", **fields})


def stream(*events):
    return "".join((item if isinstance(item, str) else json.dumps(item)) + "\n" for item in events)


class StreamLaws(IsolatedRunnerTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = self.root / "stream"
        self.adapter = OpencodeAdapter()

    def request(self, kind):
        return CliRequest(run_id="laws", step_name="exec", repo_root=str(self.root),
                          executor="opencode", model="opencode/test", effort=None,
                          prompt="p", read_only=True, result_kind=kind)

    def cli(self, kind, raw):
        binary = self.root / "mock-opencode"
        binary.write_text(f"#!{sys.executable} -B\nimport sys\nsys.stdout.buffer.write({raw!r})\n")
        binary.chmod(0o755)
        config = RunnerConfig(state_dir=self.root / "state", opencode_bin=str(binary),
                              block_on_critical_memory_pressure=False)
        return run_cli(self.request(kind), config)

    def check_paths(self, kind, raw, expected, *, overflow=None):
        self.log.write_text(raw)
        req = self.request(kind)
        with self.subTest(path="direct"):
            self.assertEqual(self.adapter.parse_output(req, raw, None)[1], expected)
        with self.subTest(path="worker file"):
            _, retained, _ = worker_output(self.log)
            self.assertEqual(self.adapter.parse_output(req, retained, None)[1], expected)
        if kind == "verifier":
            cases = [("verifier file", nullcontext())]
            if overflow is not None:
                cases.append(("verifier overflow", patch(
                    "omb_runner.adapters.opencode.EGM_RECORD_LIMIT", overflow)))
            for path, limit in cases:
                with self.subTest(path=path), limit:
                    progress = read_review_progress(self.log, final=True)
                    self.assertEqual(progress.report if progress.report_is_current else None, expected)

    def test_export_completed_jobs_uses_slot_command_and_nice(self):
        from omb_runner import capacity
        from omb_runner.adapters.opencode import OpenCodeReviewProgress
        from omb_runner.cli_runner import _export_completed_jobs

        binary = self.root / "mock-export"
        binary.write_text(
            f"#!{sys.executable} -B\nprint('{{}}')\n"
        )
        binary.chmod(0o755)
        config = RunnerConfig(state_dir=self.root / "state", opencode_bin=str(binary),
                              subprocess_nice=10, block_on_critical_memory_pressure=False)

        class Slot(capacity.Ticket):
            def __init__(self):
                self.key = None
                self.calls = []

            def command(self, argv):
                self.calls.append(list(argv))
                return super().command(argv)

        slot = Slot()
        progress = OpenCodeReviewProgress(session_id="parent")
        cmd = SimpleNamespace(cwd=str(self.root))
        self.assertEqual(_export_completed_jobs(progress, config, cmd, {}, slot), set())
        self.assertEqual(len(slot.calls), 1)
        expected = ["/usr/bin/nice", "-n", "10"] if (
            Path("/usr/bin/nice").is_file() and os.access("/usr/bin/nice", os.X_OK)
        ) else []
        self.assertEqual(slot.calls[0][:len(expected) + 1], [*expected, str(binary)])

    def test_unclosed_malformed_brace_wrapper_cannot_promote_report(self):
        from omb_runner.envelope import extract_json_objects
        from omb_runner.opencode_stream import _assembled_text_error

        for kind, payload in RESULTS.items():
            report = json.dumps(payload)
            for wrapped in ("{draft: " + report, "{draft: " + report + "}",
                            "{draft: [" + report + "]}"):
                with self.subTest(kind=kind, wrapped=wrapped[:24]):
                    self.assertIsNone(extract_json_objects(wrapped))
                    self.assertIsNotNone(_assembled_text_error(wrapped))
                    raw = stream(event("step_start"), fragment(wrapped), stop())
                    self.check_paths(kind, raw, None)
            prose = f"Checked {{foo}}:\n{report}"
            self.assertEqual(extract_json_objects(prose), [payload])
            raw = stream(event("step_start"), fragment(prose), stop())
            self.check_paths(kind, raw, payload)

    def test_brace_grammar_separates_prose_literal_from_unquoted_wrappers(self):
        from omb_runner.envelope import extract_json_objects
        from omb_runner.opencode_stream import _assembled_text_error

        for kind, payload in RESULTS.items():
            report = json.dumps(payload)
            literal_cases = (
                "A literal { precedes the response. " + report,
                "A literal { precedes the response. " + report + "\n}",
                "Checked {foo}:\n" + report,
                "Checked { path }:\n" + report,
                "{a} A literal { opens the note. " + report,
            )
            wrapper_cases = (
                "{draft: " + report,
                "{ draft : " + report,
                "{draft: " + report + "}",
                "{ draft : " + report + "}",
                "{draft: [" + report + "]}",
                "{\n draft\n:\n" + report + "\n}",
            )
            for expected, cases in ((payload, literal_cases), (None, wrapper_cases)):
                for text in cases:
                    with self.subTest(kind=kind, case=text[:28], expected=expected is not None):
                        self.assertEqual(extract_json_objects(text), [payload] if expected else None)
                        assembled = _assembled_text_error(text)
                        self.assertEqual(assembled is None, expected is not None)
                        brace = text.index("{")
                        report_start = text.index(report)
                        cuts = sorted({0, len(text), brace, brace + 1,
                                       report_start, report_start + 1, len(text) - 1})
                        for cut in cuts:
                            parts = [text[:cut], text[cut:]]
                            raw = stream(event("step_start"),
                                         *(fragment(part) for part in parts), stop())
                            with self.subTest(kind=kind, cut=cut, case=text[:20]):
                                self.check_paths(kind, raw, expected)

    def test_verifier_log_paths_distinguish_lone_surrogates(self):
        binary = self.root / "mock-verifier"
        binary.write_text(
            f"#!{sys.executable} -B\nimport json\nprint(json.dumps({VERIFIER!r}))\n"
        )
        binary.chmod(0o755)
        config = RunnerConfig(state_dir=self.root / "state", opencode_bin=str(binary),
                              block_on_critical_memory_pressure=False)
        names = ["verify:role:\ud800", "verify:role:\ud801", "verify:role:?",
                 "verify:role:caf\u00e9"]
        paths = []
        for index, step_name in enumerate(names):
            req = replace(self.request("verifier"), run_id=f"surrogate-{index}", step_name=step_name)
            result = run_cli(req, config)
            self.assertEqual(result.status, "ok", result)
            paths.append(result.stdout_log_path)
        self.assertEqual(len(set(paths)), len(names))
        self.assertIn(hashlib.sha256(b"verify:role:?").hexdigest(), Path(paths[2]).name)
        self.assertIn(hashlib.sha256(b"verify:role:caf\xc3\xa9").hexdigest(), Path(paths[3]).name)

    def test_stream_uses_shared_record_and_state_modules(self):
        from omb_runner import opencode_records, opencode_state

        self.assertIs(decode_event_line, opencode_records.decode_event_line)
        self.assertIs(is_child_line, opencode_records.is_child_line)
        reducer = OpenCodeStreamReducer(candidate_fn=lambda _: None)
        raw = stream(event("step_start"), fragment("sealed"), stop())
        for record in raw.splitlines(keepends=True):
            _, outcome = reducer.feed_record(record.encode())
        self.assertIsInstance(outcome, opencode_state.StreamStepResult)
        self.assertTrue(outcome.completed)
        self.assertEqual((outcome.completed_key, outcome.completed_text), (("str", "m"), "sealed"))

    def test_terminal_error_on_stop_vetoes_structured_result(self):
        for kind, payload in RESULTS.items():
            with self.subTest(kind=kind):
                raw = stream(event("step_start"), fragment("", structured_output=payload),
                             stop(text=BROKEN_ERROR))
                self.check_paths(kind, raw, None, overflow=2)
                result = self.cli(kind, raw.encode())
                self.assertEqual((result.status, result.retry_after_sec), ("quota_429", 15))
                split_error = stream(event("step_start"),
                                     fragment(BROKEN_ERROR[:8], structured_output=payload),
                                     stop(text=BROKEN_ERROR[8:]))
                self.check_paths(kind, split_error, None, overflow=2)
                later_error = stream(event("step_start"), fragment(json.dumps(payload)), stop(),
                                     stop(sid=None, text=BROKEN_ERROR))
                self.check_paths(kind, later_error, None, overflow=3)

    def test_nonstring_part_text_error_envelopes_fail_closed_across_paths(self):
        error_cases = (
            ("is_error_quota", {"is_error": True, "message": QUOTA}, "quota_429", 15),
            ("status_error", {"status": "error"}, "invalid_output", None),
            ("array_is_error", [{"is_error": True}], "invalid_output", None),
            ("nested_array_status", [[{"status": "error"}]], "invalid_output", None),
            ("array_is_error_quota", [{"is_error": True, "message": QUOTA}], "quota_429", 15),
        )
        for kind, payload in RESULTS.items():
            for label, value, status, retry_after in error_cases:
                with self.subTest(kind=kind, case=label):
                    raw = stream(event("step_start"), fragment(json.dumps(payload)),
                                 stop(text=value))
                    self.check_paths(kind, raw, None, overflow=2)
                    self.log.write_text(raw)
                    parent, retained, failure = worker_output(self.log)
                    self.assertEqual(parent, "parent")
                    self.assertEqual(retained, "")
                    self.assertTrue(failure)
                    if kind == "verifier":
                        progress = read_review_progress(self.log, final=True)
                        self.assertFalse(progress.report_is_current)
                        self.assertIsNone(progress.report)
                        self.assertTrue(progress.provider_error)
                    result = self.cli(kind, raw.encode())
                    self.assertEqual((result.status, result.retry_after_sec),
                                     (status, retry_after))
                    self.assertIsNone(result.structured_output)

            # The same explicit error on a response fragment fails closed.
            fragment_error = {"is_error": True, "message": QUOTA}
            raw = stream(event("step_start"),
                         event("text", part={"messageID": "m", "text": fragment_error}),
                         stop())
            with self.subTest(kind=kind, case="response_fragment"):
                self.check_paths(kind, raw, None, overflow=2)
                self.log.write_text(raw)
                self.assertEqual(worker_output(self.log)[:2], ("parent", ""))
                self.assertTrue(worker_output(self.log)[2])
                if kind == "verifier":
                    progress = read_review_progress(self.log, final=True)
                    self.assertFalse(progress.report_is_current)
                    self.assertIn("429", progress.provider_error or "")
                result = self.cli(kind, raw.encode())
                self.assertEqual(result.status, "quota_429")

            # Pre-parent safety: a sessionless explicit error is retained as a
            # process diagnostic and never certifies a response.
            raw = stream(event("text", None,
                               part={"messageID": "m", "text": fragment_error}))
            with self.subTest(kind=kind, case="pre_parent"):
                self.check_paths(kind, raw, None)
                self.log.write_text(raw)
                parent, retained, failure = worker_output(self.log)
                self.assertIsNone(parent)
                self.assertEqual(retained, "")
                self.assertIn("429", failure or "")
                result = self.cli(kind, raw.encode())
                self.assertEqual((result.status, result.session_id), ("quota_429", None))

    def test_nonstring_historical_metadata_is_inert_across_paths(self):
        inert_values = (
            {"metadata": {"is_error": True, "message": "historical 429"}},
            {"history": {"is_error": True, "message": "historical 429"}},
            {"is_error": False, "status": "ok", "message": "historical 429"},
            {"alias_history": {"is_error": True, "message": "historical 429"}},
            [{"metadata": {"is_error": True, "message": "historical 429"}}],
            [{"history": {"is_error": True, "message": "historical 429"}}],
            [[{"alias_history": {"is_error": True, "message": "historical 429"}}]],
            [{"is_error": False, "history": [{"is_error": True, "message": "historical 429"}]}],
        )
        for kind, payload in RESULTS.items():
            for index, value in enumerate(inert_values):
                with self.subTest(kind=kind, case=index):
                    raw = stream(event("step_start"), fragment(json.dumps(payload)),
                                 stop(text=value))
                    self.check_paths(kind, raw, payload, overflow=2)
                    self.log.write_text(raw)
                    parent, retained, failure = worker_output(self.log)
                    self.assertEqual(parent, "parent")
                    self.assertIsNone(failure)
                    self.assertEqual(
                        self.adapter.parse_output(self.request(kind), retained, None)[1],
                        payload,
                    )
                    if kind == "verifier":
                        progress = read_review_progress(self.log, final=True)
                        self.assertTrue(progress.report_is_current)
                        self.assertEqual(progress.report, payload)
                        self.assertIsNone(progress.provider_error)
                    result = self.cli(kind, raw.encode())
                    self.assertEqual((result.status, result.structured_output),
                                     ("ok", payload))

    def test_nonstring_error_diagnostic_omits_nested_historical_metadata(self):
        values = (
            {"is_error": True,
             "metadata": {"is_error": True, "message": "historical 429"}},
            {"is_error": True, "message": "provider failed",
             "history": [{"is_error": True, "message": "historical 429"}]},
            [{"is_error": True},
             {"metadata": {"is_error": True, "message": "historical 429"}}],
            [{"is_error": True, "message": "provider failed"},
             {"history": {"is_error": True, "message": "historical 429"}}],
            [[{"is_error": True}], {"history": {"message": "HTTP 429 historical"}}],
        )
        for kind, payload in RESULTS.items():
            for index, value in enumerate(values):
                with self.subTest(kind=kind, case=index):
                    raw = stream(event("step_start"), fragment(json.dumps(payload)),
                                 stop(text=value))
                    self.check_paths(kind, raw, None, overflow=2)
                    self.log.write_text(raw)
                    parent, retained, failure = worker_output(self.log)
                    self.assertEqual(parent, "parent")
                    self.assertEqual(retained, "")
                    self.assertTrue(failure)
                    self.assertNotIn("429", failure)
                    self.assertNotIn("historical", failure)
                    if kind == "verifier":
                        progress = read_review_progress(self.log, final=True)
                        self.assertFalse(progress.report_is_current)
                        self.assertIsNone(progress.report)
                        self.assertTrue(progress.provider_error)
                        self.assertNotIn("429", progress.provider_error)
                        self.assertNotIn("historical", progress.provider_error)
                    result = self.cli(kind, raw.encode())
                    self.assertEqual((result.status, result.retry_after_sec),
                                     ("invalid_output", None))
                    self.assertIsNone(result.structured_output)

    def test_post_gap_child_only_quota_rejected_with_default_limits(self):
        long_child = event("text", "child",
                           part={"messageID": "c", "text": "x" * 600_000})
        padded_quota = event("error", "child",
                             message="HTTP 429 child " + " " * 600_000)
        raw = "\n" * 100_000 + stream(long_child, padded_quota)
        self.log.write_text(raw)
        progress = read_review_progress(self.log, final=True)
        self.assertIsNone(progress.session_id)
        self.assertIsNone(progress.provider_error)
        self.assertFalse(progress.report_is_current)
        parent, retained, failure = worker_output(self.log)
        self.assertIsNone(parent)
        self.assertNotIn("429", failure or "")
        for kind in RESULTS:
            with self.subTest(kind=kind, case="child_only"):
                result = self.cli(kind, raw.encode())
                self.assertIsNone(result.session_id)
                self.assertNotEqual(result.status, "quota_429")
                self.assertIsNone(result.structured_output)

        # A real parent retry before the same gap remains attributable.
        parent_raw = (
            stream(event("step_start"), event("retry", message="HTTP 429 parent"))
            + "\n" * 100_000 + stream(long_child, padded_quota)
        )
        self.log.write_text(parent_raw)
        progress = read_review_progress(self.log, final=True)
        self.assertEqual(progress.session_id, "parent")
        self.assertIn("HTTP 429 parent", progress.provider_error or "")
        self.assertNotIn("child", progress.provider_error or "")
        parent, retained, failure = worker_output(self.log)
        self.assertEqual(parent, "parent")
        self.assertIn("HTTP 429 parent", failure or "")
        self.assertNotIn("child", failure or "")

    def test_child_in_worker_deadline_tail_cannot_become_parent(self):
        raw = (" " * 1_100_000 + "\n" + stream(
            event("step_start", "child"), event("error", "child", message=QUOTA)))
        self.log.write_text(raw)
        clock = SimpleNamespace(monotonic=lambda: next(ticks, 6))
        # Expire before the first read, so even a completely valid tail
        # session cannot prove parent ownership across the unread prefix.
        ticks = iter([0, 6])
        with patch("omb_runner.opencode_stream.time", clock):
            parent, retained, failure = worker_output(self.log)
        self.assertEqual((parent, retained), (None, ""))
        self.assertNotIn("429", failure or "")
        ticks = iter([0, 6])
        with patch("omb_runner.opencode_stream.time", clock):
            result = self.cli("worker", raw.encode())
        self.assertEqual((result.session_id, result.status, result.retry_after_sec),
                         (None, "invalid_output", None))

    def test_verifier_cli_does_not_reattribute_overflow_child_diagnostics(self):
        raw = (" " * 600_000 + "\n" + stream(
            event("step_start", "child"),
            {"sessionID": "child", "is_error": True, "message": QUOTA})).encode()
        with patch("omb_runner.adapters.opencode.EGM_LOG_LIMIT", 1):
            result = self.cli("verifier", raw)
        self.assertEqual((result.session_id, result.status, result.retry_after_sec),
                         (None, "invalid_output", None))

    def test_nested_historical_error_at_fragment_boundary(self):
        error = json.dumps({"is_error": True, "message": QUOTA})
        for kind, payload in RESULTS.items():
            with self.subTest(kind=kind):
                prefix = '{"auxiliary":'
                suffix = '}\n' + json.dumps(payload)
                for pieces in ((prefix + error + suffix,), (prefix, error, suffix)):
                    raw = stream(event("step_start"), *(fragment(piece) for piece in pieces), stop())
                    self.check_paths(kind, raw, payload)

    def test_record_depth_applies_to_single_json_and_jsonl(self):
        raw = ('{"type":"error","is_error":true,"message":"' + QUOTA +
               '","nested":' + "[" * 512 + "]" * 512 + '}\n')
        for kind in RESULTS:
            for text in (raw, stream(event("step_start")) + raw):
                with self.subTest(kind=kind, single=text == raw):
                    result = self.cli(kind, text.encode())
                    self.assertEqual((result.status, result.retry_after_sec), ("invalid_output", None))

    def test_overflow_keeps_sealed_report_and_can_finish_contiguously(self):
        raw = stream(event("step_start"), fragment(json.dumps(VERIFIER)), stop(),
                     event("error", "child", message=QUOTA))
        for limit in (2, 3):
            with self.subTest(limit=limit):
                self.check_paths("verifier", raw, VERIFIER, overflow=limit)

    def test_sessionless_event_fragments_require_matching_stop(self):
        for kind, payload in RESULTS.items():
            raw = stream(fragment("", sid=None), fragment(json.dumps(payload), sid=None))
            with self.subTest(kind=kind):
                self.check_paths(kind, raw, None, overflow=1)
                self.check_paths(kind, raw + stream(stop("other", sid=None)), None, overflow=1)
                completed = raw + stream(stop(sid=None))
                self.check_paths(kind, completed, payload, overflow=1)
                self.check_paths(kind, stream(event("step_start", None)) + completed, None, overflow=1)

    def test_direct_sessionless_failure_diagnostic_is_partition_independent(self):
        failure = dict(VERIFIER, verdict="fail", findings=["BLOCKER: missing guard"])
        earlier = json.dumps(VERIFIER)
        req = self.request("verifier")
        for report, expected in ((failure, failure), (VERIFIER, None)):
            body = json.dumps(report)
            for cut in range(1, len(body) + 1):
                parts = [body[:cut], body[cut:]] if cut < len(body) else [body]
                with self.subTest(verdict=report["verdict"], cut=cut):
                    # Superseded text on the first message cannot displace the second.
                    distinct = stream(fragment(earlier, "first", None),
                                      *(fragment(part, "last", None) for part in parts),
                                      fragment(" Done.", "first", None))
                    # Missing IDs assemble into one message, even across JSON objects.
                    default = stream(*(event("text", None, part={"text": part})
                                       for part in [earlier + "\n", *parts]))
                    for raw in (distinct, default):
                        self.assertEqual(self.adapter.parse_output(req, raw, None), (None, expected))

    def test_direct_failure_diagnostic_never_becomes_a_runner_result(self):
        failure = dict(VERIFIER, verdict="fail", findings=["BLOCKER: missing guard"])
        req = self.request("verifier")
        fragments = (fragment(json.dumps(failure), sid=None),)
        for raw in (stream(*fragments).rstrip("\n"), stream(fragment("", sid=None), *fragments)):
            self.assertEqual(self.adapter.parse_output(req, raw, None), (None, failure))
            self.assertEqual(self.adapter.parse_output(self.request("worker"), raw, None), (None, None))
            self.log.write_text(raw)
            self.assertEqual(worker_output(self.log)[:2], (None, ""))
            for limit in (nullcontext(), patch("omb_runner.adapters.opencode.EGM_RECORD_LIMIT", 1)):
                with limit:
                    progress = read_review_progress(self.log, final=True)
                self.assertIsNone(progress.report)
                self.assertFalse(progress.report_is_current)
            result = self.cli("verifier", raw.encode())
            self.assertEqual((result.status, result.session_id, result.structured_output),
                             ("invalid_output", None, None))

        completed = stream(*fragments, stop(sid=None))
        result = self.cli("verifier", completed.encode())
        self.assertEqual((result.status, result.structured_output), ("ok", failure))

    def test_direct_failure_diagnostic_rejects_scoped_or_malformed_evidence(self):
        failure = dict(VERIFIER, verdict="fail")
        body = json.dumps(failure)
        fail_part = fragment(body, sid=None)
        req = self.request("verifier")
        cases = {
            "scoped": stream(fragment(body, sid="child")),
            "scoped prefix": stream(fragment("child text", sid="child"), fail_part),
            "scoped part": stream(event("text", None, part={"text": body, "sessionID": "child"})),
            "malformed session": stream(fragment(body, sid=None, sessionID=[])),
            "explicit start": stream(event("step_start", None), fail_part),
            "wrong stop": stream(fail_part, stop("other", sid=None)),
            "tool event": stream(event("tool_result", None), fail_part),
            "superseded fail": stream(fail_part, fragment(json.dumps(VERIFIER), "later", None)),
            "broken record": stream(fail_part, '{"type":"text"'),
            "broken body": stream(fail_part, fragment(BROKEN_ERROR, sid=None)),
            "malformed identity": stream(fragment(body, mid=None, sid=None)),
            "malformed report": stream(fragment(json.dumps(dict(failure, findings="invalid")), sid=None)),
            "structured channel": stream(fragment(body, sid=None, structured_output=failure)),
            "inline verdict": stream(fragment(body, sid=None, **VERIFIER)),
            "error channel": stream(fragment(body, sid=None, result={"is_error": True})),
            "error body": stream(fragment('{"is_error":true}\n' + body, sid=None)),
            "array wrapper": "[\n" + stream(fail_part) + "]\n",
            "non-fail verdict": stream(fragment(json.dumps(dict(failure, verdict="blocked")), sid=None)),
        }
        for case, raw in cases.items():
            with self.subTest(case=case):
                self.assertIsNone(self.adapter.parse_output(req, raw, None)[1])
        for modified in (replace(req, resume_session_id="parent"),
                         replace(req, egm_required_jobs=("review",))):
            self.assertIsNone(self.adapter.parse_output(modified, stream(fail_part), None)[1])
        raw = stream(fragment("", sid=None), fail_part)
        with patch("omb_runner.opencode_stream.MAX_PARSE_STDOUT_BYTES", len(raw.encode()) - 1):
            self.assertIsNone(self.adapter.parse_output(req, raw, None)[1])

    def test_gap_preserves_sealed_evidence_but_an_observed_reset_cancels_it(self):
        filler = stream(event("text", "child", text=" " * 1_100_000))
        foreign = stream(event("error", "child", message=QUOTA))
        for before, after, expected in (
            ("sealed", foreign, VERIFIER),
            ("sealed", stream(event("tool_result")) + foreign, None),
            ("partial", stream(stop()) + foreign, None),
            ("partial", stream(event("step_start"), fragment(json.dumps(VERIFIER)), stop()) + foreign,
             VERIFIER),
        ):
            prefix = stream(event("step_start"), fragment(json.dumps(VERIFIER)))
            if before == "sealed":
                prefix += stream(stop())
            with self.subTest(before=before, after=after[:40]):
                self.log.write_text(prefix + filler + after)
                with patch("omb_runner.adapters.opencode.EGM_RECORD_LIMIT", prefix.count("\n")):
                    progress = read_review_progress(self.log, final=True)
                self.assertEqual(progress.session_id, "parent")
                self.assertIsNone(progress.provider_error)
                self.assertEqual(progress.report if progress.report_is_current else None, expected)
                ticks = iter([0] * (prefix.count("\n") + 1))
                clock = SimpleNamespace(monotonic=lambda: next(ticks, 6))
                with patch("omb_runner.opencode_stream.time", clock):
                    parent, retained, diagnostics = worker_output(self.log)
                self.assertEqual(parent, "parent")
                self.assertNotIn("429", diagnostics or "")
                self.assertEqual(self.adapter.parse_output(self.request("verifier"), retained, None)[1],
                                 expected)

    def test_overflow_cannot_restore_a_report_invalidated_by_oversized_parent_record(self):
        self.log.write_text(stream(event("step_start"), fragment(json.dumps(VERIFIER)), stop(),
                                   event("text", text="x" * 600_000),
                                   event("error", "child", message=QUOTA)))
        with patch("omb_runner.adapters.opencode.EGM_EVENT_LIMIT", 512):
            progress = read_review_progress(self.log, final=True)
        self.assertEqual(progress.session_id, "parent")
        self.assertFalse(progress.report_is_current)
        self.assertIsNone(progress.report)

    def test_delayed_superseded_fragment_invalidates_a_later_seal(self):
        raw = stream(event("step_start"), fragment("old", mid="old"),
                     fragment(json.dumps(VERIFIER)), stop(), fragment("late", mid="old"))
        self.check_paths("verifier", raw, None, overflow=4)

    def test_confirmed_parent_tail_quota_survives_gap(self):
        prefix = stream(event("step_start"))
        raw = (prefix + stream(event("text", "child", text=" " * 1_100_000),
                               event("error", message=QUOTA),
                               event("error", "child", message="HTTP 401 unauthorized")))
        self.log.write_text(raw)
        ticks = iter([0, 0])
        with patch("omb_runner.opencode_stream.time", SimpleNamespace(monotonic=lambda: next(ticks, 6))):
            parent, _, diagnostic = worker_output(self.log)
        with patch("omb_runner.adapters.opencode.EGM_RECORD_LIMIT", 1):
            progress = read_review_progress(self.log, final=True)
        self.assertEqual((parent, progress.session_id), ("parent", "parent"))
        for logs in (diagnostic, progress.provider_error):
            self.assertIn(QUOTA, logs or "")
            self.assertNotIn("401", logs or "")

    def test_startup_error_can_diagnose_without_authorizing_resume(self):
        for body in (event("error", "child", message=QUOTA),
                     event("step_start", "child", is_error=True, message=QUOTA)):
            raw = stream(body).encode()
            for kind in RESULTS:
                with self.subTest(body=body["type"], kind=kind):
                    result = self.cli(kind, raw)
                    self.assertEqual((result.session_id, result.status, result.retry_after_sec),
                                     (None, "quota_429", 15))

    def test_scoped_startup_error_cannot_attach_to_sessionless_response(self):
        self.log.write_text(stream(event("error", "child", message=QUOTA),
                                   fragment(json.dumps(VERIFIER), sid=None), stop(sid=None)))
        parent, retained, diagnostics = worker_output(self.log)
        self.assertIsNone(parent)
        self.assertIsNone(diagnostics)
        self.assertEqual(self.adapter.parse_output(self.request("verifier"), retained, None),
                         (None, VERIFIER))
        progress = read_review_progress(self.log, final=True)
        self.assertEqual((progress.session_id, progress.report, progress.provider_error),
                         (None, VERIFIER, None))

    def test_sessionless_matching_stop_recovers_process_retry(self):
        self.log.write_text(stream(event("retry", None, message=QUOTA),
                                   fragment(json.dumps(VERIFIER), sid=None), stop(sid=None)))
        _, retained, diagnostics = worker_output(self.log)
        self.assertIsNone(diagnostics)
        self.assertEqual(self.adapter.parse_output(self.request("verifier"), retained, None)[1], VERIFIER)
        for limit in (nullcontext(), patch("omb_runner.adapters.opencode.EGM_RECORD_LIMIT", 1)):
            with limit:
                progress = read_review_progress(self.log, final=True)
            self.assertEqual((progress.report, progress.provider_error), (VERIFIER, None))

    def test_outer_array_cannot_supply_session_or_diagnostics(self):
        wrapped = "[\n" + json.dumps(event("step_start", "child")) + "\n]\n"
        self.log.write_text(wrapped)
        self.assertIsNone(self.adapter.parse_output(self.request("worker"), wrapped, None)[0])
        self.assertIsNone(worker_output(self.log)[0])
        self.assertIsNone(read_review_progress(self.log, final=True).session_id)
        wrapped_error = "[\n" + json.dumps(event("error", "child", message=QUOTA)) + "\n]\n"
        self.log.write_text(wrapped_error)
        self.assertNotIn("429", worker_output(self.log)[2] or "")
        with patch("omb_runner.adapters.opencode.EGM_RECORD_LIMIT", 1):
            progress = read_review_progress(self.log, final=True)
        self.assertIsNone(progress.provider_error)

    def test_legacy_raw_reports_remain_standalone(self):
        for kind, payload in RESULTS.items():
            raw = json.dumps(payload, indent=2).encode()
            self.log.write_bytes(raw)
            with self.subTest(kind=kind):
                self.assertEqual(self.adapter.parse_output(self.request(kind), raw.decode(), None),
                                 (None, payload))
                self.assertEqual(worker_output(self.log), (None, raw.decode(), None))
                result = self.cli(kind, raw)
                self.assertEqual((result.status, result.structured_output), ("ok", payload))

    def test_invalid_utf8_is_rejected_before_classification(self):
        raw = b'{"type":"error","is_error":true,"message":"' + QUOTA.encode() + b' \xed\xa0\x80"}\n'
        for kind in RESULTS:
            with self.subTest(kind=kind):
                result = self.cli(kind, raw)
                self.assertEqual((result.status, result.retry_after_sec), ("invalid_output", None))
        # JSON escapes remain legal and raw IDs are compared before the
        # already-established UTF-8-safe output boundary.
        valid = raw.replace(b"\xed\xa0\x80", br"\ud800")
        self.assertTrue(decode_event_line(valid)["message"].endswith("\ud800"))

    def test_duplicate_ownership_and_validation_with_oversized_records(self):
        prefix = stream(event("step_start"), fragment(json.dumps(VERIFIER)), stop()).encode()
        padding = b'"pad":"' + b"x" * 20_000 + b'"'
        cases = (
            (b'{"sessionID":"parent","sessionID":"child",' + padding + b'}', True),
            (b'{"sessionID":"child","sessionID":"parent",' + padding + b'}', False),
            (b'{"session":{' + padding + b'},"session":{"id":"x","sessionID":"child"}}', True),
            (b'{"sessionID":"child","session_id":"' + b"x" * 4500 + b'"}', None),
            (b'{"sessionID":"child",' + padding + b',"bad":"\xff"}', False),
            (b'{"sessionID":"child",' + padding + b',"bad":' + b"[" * 512 + b"]" * 512 + b"}", False),
        )
        for raw, expected in cases:
            with self.subTest(record=raw[:85]):
                # A valid but uncaptured higher-precedence ID is foreign in
                # the full decode and ambiguous in the bounded ownership proof.
                full = expected is not False
                child = expected is True
                self.assertEqual(is_child_line(raw, "parent"), child)
                self.log.write_bytes(prefix + raw + b"\n")
                normal = read_review_progress(self.log, final=True)
                with patch("omb_runner.adapters.opencode.EGM_EVENT_LIMIT", 512):
                    overflow = read_review_progress(self.log, final=True)
                self.assertEqual(normal.report_is_current, full)
                self.assertEqual(overflow.report_is_current, child)

    def test_seeded_partitions_against_independent_text_specification(self):
        rng = random.Random(390512)
        historical = json.dumps({"is_error": True, "message": QUOTA})
        for kind, payload in RESULTS.items():
            report = json.dumps(payload)
            cases = [
                (report, None),
                ('{"history":' + historical + '}\n' + report, None),
                (report + "\n" + historical, payload),
                (report + "\n" + BROKEN_ERROR, payload),
                ("[" + report + "]", payload),
                ("", payload),
            ]
            for body, structured in cases:
                # The generator only emits newline-separated JSON object
                # candidates, malformed objects, or an explicit array wrapper.
                # On that language the standard JSON decoder is a small,
                # independent oracle for outer structure and error flags.
                expected = structured
                for line in body.splitlines():
                    try:
                        obj = json.loads(line)
                    except ValueError:
                        expected = None
                        break
                    if not isinstance(obj, dict) or obj.get("is_error") is True:
                        expected = None
                        break
                    if obj == payload:
                        expected = payload
                for partition in range(8):
                    forced = body.find(historical)
                    cuts = {0, len(body)}
                    if forced >= 0:
                        cuts.update((forced, forced + len(historical)))
                    if partition:
                        cuts.update(rng.sample(range(1, len(body)), min(partition, max(0, len(body) - 1))))
                    points = sorted(cuts)
                    parts = [body[lo:hi] for lo, hi in zip(points, points[1:])] or [""]
                    sid = "parent" if partition % 2 == 0 else None
                    events = [event("step_start", sid)] if sid else []
                    for i, part in enumerate(parts):
                        fields = {"structured_output": structured} if i == 0 and structured else {}
                        events.append(fragment(part, sid=sid, **fields))
                        if sid is not None and rng.randrange(2):
                            events.append(event("retry", "child", message=QUOTA))
                    events.append(stop(sid=sid))
                    with self.subTest(kind=kind, body=body[:24], partition=partition):
                        self.check_paths(kind, stream(*events), expected, overflow=1)

    def test_lean_abstract_traces_match_python_reducer(self):
        lean = shutil.which("lean")
        fallback = Path(__file__).resolve().parents[3] / "lean/bin/lean"
        if lean is None and fallback.is_file():
            lean = str(fallback)
        if lean is None:
            self.skipTest("Lean 4 executable unavailable")
        model = Path(__file__).resolve().parents[1] / "model/Stream.lean"
        samples = [
            "g;s 2;f 2 1;t 2 1;r 2",
            "s 1;f 1 1;g;t 1 1;s 1;f 1 1;t 1 1",
            "s 1;f 1 1;t 1 1;g;r 2;i 1",
            "s 1;r 1;f 1 1;f 1 2;f 1 1;t 1 1;f 1 2;t 1 2;s 1;f 1 2;t 1 2",
            "f 0 1;e 0 1;f 0 1;t 0 1;s 0;f 0 2;t 0 2;s 1;f 1 1;t 1 1",
        ]
        rng = random.Random(39)
        alphabet = ("s 1", "f 1 1", "f 1 2", "t 1 1", "t 1 2", "e 1 1", "r 1",
                    "i 1", "s 2", "f 2 1", "t 2 1", "r 2", "g")
        for _ in range(24):
            samples.append("s 1;" + ";".join(rng.choices(alphabet, k=8)))
        prefixes = sorted({";".join(sample.split(";")[:n]) for sample in samples
                           for n in range(1, len(sample.split(";")) + 1)})
        proc = subprocess.run([lean, "--run", str(model), *prefixes],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(len(proc.stdout.splitlines()), len(prefixes), proc.stderr)
        for trace, lean_view in zip(prefixes, proc.stdout.splitlines()):
            with self.subTest(trace=trace):
                reducer = OpenCodeStreamReducer(candidate_fn=lambda _: None)
                sealed = "0"
                for command in trace.split(";"):
                    op, *args = command.split()
                    if op == "g":
                        reducer.feed_gap()
                        continue
                    sid = None if args[0] == "0" else args[0]
                    if op == "s":
                        item = event("step_start", sid)
                    elif op == "f":
                        item = fragment("body", args[1], sid)
                    elif op == "t":
                        item = stop(args[1], sid)
                    elif op == "e":
                        item = stop(args[1], sid, text=BROKEN_ERROR)
                    elif op == "i":
                        item = event("tool_result", sid)
                    else:
                        item = event("retry", sid, message=QUOTA)
                    _, outcome = reducer.feed_record(stream(item).encode())
                    if outcome.completed:
                        sealed = args[1]
                diagnostic = (0 if reducer.provider_error is None else
                              1 if reducer.failure_retry_only else 2)
                view = [
                    reducer.parent or "0",
                    reducer.active_key[1] if reducer.active_key else "0",
                    sealed if reducer.finished else "0",
                    str(diagnostic),
                    str(reducer.parent_discovery_closed).lower(),
                    str(reducer.invalid_stream).lower(),
                ]
                self.assertEqual(lean_view, ",".join(view))
