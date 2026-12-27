"""Regression tests for PR #39 official review (8 findings).

Each test drives the real parser/adapter paths (no fixtures bypassing the
production code) and would fail (or take quadratic time) on e99b942.
"""
import io
import json
import time
import unittest
from dataclasses import replace
from pathlib import Path
import tempfile

from omb_runner.adapters.agy import AgyAdapter
from omb_runner.adapters.base import (
    CliRequest,
    extract_expected_from_envelope,
    parse_terminal_json_output,
)
from omb_runner.adapters.codex import CodexAdapter
from omb_runner.adapters.cursor import CursorAdapter
from omb_runner.adapters.opencode import (
    OpencodeAdapter,
    _extract_progress_report,
    _overflow_progress,
    read_review_progress,
    read_verifier_output,
)
from omb_runner.envelope import extract_session_id_from_obj
from omb_runner.opencode_stream import (
    OpenCodeStreamReducer,
    is_child_line,
    worker_output,
)
from omb_runner.provider_diagnostics import provider_failure

WORKER = {"status": "completed", "changed_files": [], "commit_sha": None,
          "test_summary": "ok", "remaining_issues": [], "question": None}
VERIFIER = {"role": "verifier", "verdict": "pass", "findings": [],
            "checked_sha": "x", "evidence": [], "unverified_items": [],
            "next_action": "none"}


def ev(kind, **kw):
    d = {"type": kind, "sessionID": "parent"}
    d.update(kw)
    return d


START = ev("step_start")
TEXT = ev("text", part={"messageID": "m", "text": json.dumps(WORKER)})
FINISH = ev("step_finish", part={"messageID": "m", "reason": "stop"})


def req(kind="worker", **kw):
    return CliRequest(run_id="r", step_name="s", repo_root=".", executor="opencode",
                      model="m", effort="default", prompt="t", result_kind=kind, **kw)


def stream(*events):
    return "\n".join(e if isinstance(e, str) else json.dumps(e) for e in events)


class SessionAttributionTests(unittest.TestCase):
    def test_child_line_respects_full_key_precedence(self):
        self.assertEqual(extract_session_id_from_obj(
            {"sessionID": "child", "session_id": "parent"}), "parent")
        for raw, expected in [
            (b'{"sessionID":"child","session_id":"parent","type":"error","message":', False),
            (b'{"thread_id":"t1","sessionID":"parent","type":"error","message":', False),
            (b'{"sessionID":"child","type":"error","message":"x"}', True),
            (b'{"sessionID":"child","sessionID":"parent","type":"text"}', False),
            (b'{"sessionID":"parent","sessionID":"child","type":"text"}', True),
            (b'{"thread":{"session_id":"child"},"type":"text"}', True),
            (b'{"session_id":123,"thread_id":"child"}', True),
            (b'{"session_id":null,"thread_id":"child"}', True),
            (b'{"note":"a \\" } b","sessionID":"child"}', True),
        ]:
            with self.subTest(raw=raw[:50]):
                self.assertIs(is_child_line(raw, "parent"), expected)
        self.assertFalse(is_child_line(b'{"sessionID":"child"}', None))
        self.assertFalse(is_child_line(b'', "parent"))

    def test_child_line_large_and_truncated(self):
        big = json.dumps({"text": "x" * 200_000, "sessionID": "child"}).encode()
        t0 = time.monotonic()
        self.assertTrue(is_child_line(big, "parent"))
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertFalse(is_child_line(big[:50_000], "parent"))

    def test_corrupt_parent_line_discards_response_everywhere(self):
        corrupt = '{"sessionID":"child","session_id":"parent","type":"error","message":'
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "events"
            p.write_text(stream(START, TEXT, corrupt, FINISH))
            parent, output, failure = worker_output(p)
            self.assertEqual((parent, output), ("parent", ""))
            self.assertTrue(failure)
            vtext = ev("text", part={"messageID": "m", "text": json.dumps(VERIFIER)})
            p.write_text(stream(START, vtext, corrupt, FINISH))
            progress = read_review_progress(p, final=True)
            self.assertFalse(progress.report_is_current)
            self.assertIsNone(progress.report)

    def test_complete_child_line_is_skipped(self):
        child = '{"sessionID":"child","type":"error","message":"x"}'
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "events"
            p.write_text(stream(START, TEXT, child, FINISH))
            parent, output, failure = worker_output(p)
            self.assertEqual(parent, "parent")
            self.assertIsNone(failure)
            self.assertEqual(OpencodeAdapter().parse_output(req(), output, None)[1], WORKER)


class VerifierJsonTests(unittest.TestCase):
    def test_auxiliary_json_snippet_does_not_discard_verdict(self):
        text = 'Observed {"foo": 1} ' + json.dumps(VERIFIER)
        self.assertEqual(_extract_progress_report(text), VERIFIER)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "events"
            p.write_text(stream(START, ev("text", part={"messageID": "m", "text": text}), FINISH))
            progress = read_review_progress(p, final=True)
            self.assertTrue(progress.report_is_current)
            self.assertEqual(progress.report, VERIFIER)


class DiagnosticCostTests(unittest.TestCase):
    def test_linear_on_adversarial_diagnostics(self):
        for label, text in [("5xx", "502 " * 20_000),
                            ("retry-ws", "429 retry-after" + " " * 50_000 + "x")]:
            with self.subTest(label=label):
                t0 = time.monotonic()
                provider_failure(text)
                self.assertLess(time.monotonic() - t0, 2.0)


class UnfinishedWorkerTests(unittest.TestCase):
    def test_direct_worker_requires_step_completion(self):
        adapter = OpencodeAdapter()
        self.assertIsNone(adapter.parse_output(
            req(), stream(START, TEXT), None)[1])
        self.assertEqual(adapter.parse_output(
            req(), stream(START, TEXT, FINISH), None)[1], WORKER)
        # Legacy typeless output (no step protocol) still parses.
        self.assertEqual(adapter.parse_output(
            req("worker", resume_session_id="parent"),
            json.dumps({"sessionID": "parent", "result": WORKER}), None)[1], WORKER)
        # Verifier parity: unfinished verifier also rejected.
        vtext = ev("text", part={"messageID": "m", "text": json.dumps(VERIFIER)})
        self.assertIsNone(adapter.parse_output(
            req("verifier"), stream(START, vtext), None)[1])


class StreamParityTests(unittest.TestCase):
    def test_structured_key_reuse_after_finish(self):  # (a)
        s1 = ev("text", part={"messageID": "m1", "structured_output": WORKER})
        f1 = ev("step_finish", part={"messageID": "m1", "reason": "stop"})
        s2 = ev("text", part={"messageID": "m1",
                              "structured_output": dict(WORKER, test_summary="second")})
        adapter = OpencodeAdapter()
        self.assertEqual(adapter.parse_output(
            req(), stream(START, s1, f1, s2, f1), None)[1],
            dict(WORKER, test_summary="second"))

    def test_interleaved_thinking_preserves_structured_resumed(self):  # (b)
        s1 = ev("text", part={"messageID": "m1", "structured_output": WORKER})
        f1 = ev("step_finish", part={"messageID": "m1", "reason": "stop"})
        resumed = req(resume_session_id="parent")
        for kind in ("thinking", "reasoning"):
            with self.subTest(kind=kind):
                self.assertEqual(OpencodeAdapter().parse_output(
                    resumed,
                    stream(s1, ev(kind, part={"messageID": "m1"}), f1), None)[1], WORKER)

    def test_invalid_stream_until_parent_step_start(self):  # (c)
        adapter = OpencodeAdapter()
        self.assertIsNone(adapter.parse_output(
            req(), stream(START, '{"type": broken', TEXT, FINISH), None)[1])
        self.assertEqual(adapter.parse_output(
            req(), stream(START, '{"type": broken', START, TEXT, FINISH), None)[1], WORKER)

    def test_overflow_preserves_malformed_type_diagnostic(self):  # (d)
        reducer = OpenCodeStreamReducer(
            resume_session_id="parent", failed=True,
            candidate_fn=lambda v: None, diagnostic_limit=65536, collect_chunks=False)
        data = (json.dumps(START) + "\n" + json.dumps(
            {"type": [], "is_error": True, "sessionID": "parent", "result": "boom"}) + "\n").encode()
        progress = _overflow_progress(io.BytesIO(data), len(data), reducer, final=True)
        self.assertEqual(progress.session_id, "parent")
        self.assertIn("boom", progress.provider_error or "")


class EnvelopeChannelTests(unittest.TestCase):
    def test_conflicting_error_channel_fails_closed(self):
        envelope = {"structured_output": WORKER, "result": {"is_error": True}}
        self.assertIsNone(extract_expected_from_envelope(
            envelope, ("structured_output", "result")))
        for adapter in (AgyAdapter(), CursorAdapter()):
            with self.subTest(adapter=adapter.name):
                self.assertIsNone(adapter.parse_output(
                    req(), json.dumps(envelope), None)[1])


class JsonlFramingTests(unittest.TestCase):
    def test_u2028_inside_json_string_does_not_split(self):
        payload = dict(WORKER, test_summary="a\u2028b\u2029c")
        line = json.dumps({"type": "text", "sessionID": "p", "result": payload},
                          ensure_ascii=False)
        for adapter in (AgyAdapter(), CursorAdapter()):
            with self.subTest(adapter=adapter.name):
                self.assertEqual(adapter.parse_output(req(), line, None)[1], payload)
        # Multi-line JSONL: first record intact despite U+2028, second wins.
        tail = line + "\n" + json.dumps({"type": "text", "result": WORKER})
        self.assertEqual(parse_terminal_json_output(tail, ("result",))[1], WORKER)

    def test_deeply_nested_line_fails_closed_not_crash(self):
        nested = '{"result": ' + "[" * 5000 + "]" * 5000 + "}"
        self.assertEqual(parse_terminal_json_output(nested, ("result",)), (None, None))

    @staticmethod
    def _codex_stream(payload, sep="\n"):
        events = [
            {"type": "thread.started", "thread_id": "thr-1"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {
                "type": "agent_message",
                "text": json.dumps(payload, ensure_ascii=False)}},
            {"type": "turn.completed"},
        ]
        return sep.join(json.dumps(e, ensure_ascii=False) for e in events)

    def test_codex_u2028_u2029_inside_json_string_does_not_split(self):
        # Regression [jsonl-framing-divergence]: CodexAdapter used
        # splitlines(), which splits valid JSON strings containing
        # unescaped U+2028/U+2029 and returned None where the other
        # adapters (via the shared "\n" framing) succeed.
        payload = dict(WORKER, test_summary="a\u2028b\u2029c")
        sid, parsed = CodexAdapter().parse_output(req(), self._codex_stream(payload), None)
        self.assertEqual(sid, "thr-1")
        self.assertEqual(parsed, payload)

    def test_codex_crlf_and_ordinary_json_jsonl_framing(self):
        adapter = CodexAdapter()
        # CRLF-framed JSONL keeps per-record ownership.
        sid, parsed = adapter.parse_output(
            req(), self._codex_stream(WORKER, sep="\r\n") + "\r\n", None)
        self.assertEqual((sid, parsed), ("thr-1", WORKER))
        # Ordinary single JSON and typeless JSONL envelopes.
        self.assertEqual(adapter.parse_output(req(), json.dumps(WORKER), None), (None, WORKER))
        self.assertEqual(
            adapter.parse_output(req(), json.dumps({"result": WORKER}), None), (None, WORKER))
        first = dict(WORKER, test_summary="first")
        second = dict(WORKER, test_summary="second")
        tail = json.dumps(first) + "\n" + json.dumps(second)
        self.assertEqual(adapter.parse_output(req(), tail, None), (None, second))

    def test_codex_deep_and_malformed_lines_fail_closed_without_resurrecting(self):
        adapter = CodexAdapter()
        valid = self._codex_stream(WORKER)
        # Deeply nested line raises RecursionError in a bare json.loads;
        # the shared safe decoder must yield None, reset the candidate,
        # and never resurrect the earlier completed response.
        nested = '{"item": ' + "[" * 20000 + "]" * 20000 + "}"
        self.assertEqual(adapter.parse_output(req(), valid + "\n" + nested, None),
                         ("thr-1", None))
        self.assertEqual(adapter.parse_output(req(), nested, None), (None, None))
        # Malformed / non-JSON adjacency likewise resets (no stale success).
        self.assertEqual(adapter.parse_output(req(), valid + "\nnot-json", None),
                         ("thr-1", None))
        # A later non-terminal item must not resurrect the agent message.
        tool_tail = valid + "\n" + json.dumps(
            {"type": "item.completed", "item": {"type": "command_execution", "output": "ok"}})
        self.assertEqual(adapter.parse_output(req(), tool_tail, None), ("thr-1", None))
        # Unclosed turn stays incomplete (not promoted to completed).
        unclosed = "\n".join(self._codex_stream(WORKER).split("\n")[:-1])
        self.assertEqual(adapter.parse_output(req(), unclosed, None), ("thr-1", None))


class LayeringAndVerifierFallbackTests(unittest.TestCase):
    def test_no_back_edge_imports(self):
        root = Path(__file__).resolve().parents[1] / "src" / "omb_runner"
        stream_src = (root / "opencode_stream.py").read_text()
        runner_src = (root / "cli_runner.py").read_text()
        self.assertNotIn("from .adapters", stream_src)
        self.assertNotIn("adapters.base", stream_src)
        self.assertNotIn("parse_single_envelope", runner_src)
        self.assertNotIn("plain_diagnostics", runner_src.split("def run_cli")[1]
                         .split("def ")[0] if "def run_cli" in runner_src else "")

    def test_resumed_verifier_single_envelope_fallback_bounded(self):
        adapter = OpencodeAdapter()
        resumed = req("verifier", resume_session_id="parent")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "events"
            # Multi-line JSONL, non-zero: stream diagnostics win; the
            # single-envelope fallback must not rescan the whole file.
            p.write_text(stream(
                ev("error", message="stream-429"),
                ev("text", part={"messageID": "m", "text": "hi"})))
            progress, sid, structured = read_verifier_output(
                adapter, resumed, p, exit_code=1)
            self.assertIsNone(structured)
            self.assertIn("stream-429", progress.provider_error or "")
            # Single-envelope diagnostic still resolves for resumed verifiers.
            p.write_text(json.dumps(
                {"is_error": True, "sessionID": "parent", "result": "single-429"}))
            progress, sid, structured = read_verifier_output(
                adapter, resumed, p, exit_code=1)
            self.assertIn("single-429", progress.provider_error or "")
            # Foreign single envelope never establishes a result.
            p.write_text(json.dumps({"sessionID": "child", "result": VERIFIER}))
            progress, sid, structured = read_verifier_output(
                adapter, resumed, p, exit_code=0)
            self.assertIsNone(structured)


if __name__ == "__main__":
    unittest.main()
