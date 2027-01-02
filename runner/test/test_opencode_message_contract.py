"""Table-driven OpenCode JSONL message-state and record-validation contracts."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from omb_runner.adapters.base import CliRequest
from omb_runner.adapters.opencode import OpencodeAdapter, read_review_progress
from omb_runner.opencode_stream import (
    _MAX_SKIP_DEPTH,
    decode_event_line,
    is_child_line,
    worker_output,
)

WORKER = {
    "status": "completed",
    "changed_files": [],
    "commit_sha": None,
    "test_summary": "ok",
    "remaining_issues": [],
    "question": None,
}
VERIFIER = {
    "role": "docs-auditor",
    "verdict": "pass",
    "findings": [],
    "checked_sha": "a" * 40,
    "evidence": ["ok"],
    "unverified_items": [],
    "next_action": None,
}
PAYLOADS = {"worker": WORKER, "verifier": VERIFIER}
TRUNCATED_ERROR = '{"is_error": true, "message": "request failed'
TRUNCATED_QUOTA = '{"is_error": true, "message": "HTTP 429 quota"'


def _ev(kind, **fields):
    return {"type": kind, "sessionID": "parent", **fields}


def _start():
    return _ev("step_start")


def _text(text, *, mid="m", part_id=None, structured=None):
    part = {"messageID": mid, "text": text}
    if part_id is not None:
        part["id"] = part_id
    event = _ev("text", part=part)
    if structured is not None:
        event["structured_output"] = structured
    return event


def _finish(mid="m"):
    return _ev("step_finish", part={"messageID": mid, "reason": "stop"})


def _split(text, points):
    cuts = sorted({p for p in points if 0 < p < len(text)})
    bounds = [0, *cuts, len(text)]
    return [text[bounds[i]:bounds[i + 1]] for i in range(len(bounds) - 1)]


def _request(kind):
    return CliRequest(
        run_id="contract", step_name="verify" if kind == "verifier" else "exec",
        repo_root=".", executor="opencode", model="opencode/test",
        effort=None, prompt="contract", read_only=True, result_kind=kind,
    )


class _PathMixin:
    def evaluate(self, events, kind, expected):
        raw = "".join(
            (event if isinstance(event, str) else json.dumps(event, ensure_ascii=False)) + "\n"
            for event in events
        )
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "events.jsonl"
            log.write_text(raw, encoding="utf-8")
            adapter = OpencodeAdapter()
            req = _request(kind)
            direct = adapter.parse_output(req, raw, None)
            parent, retained, failure = worker_output(log)
            reparse = adapter.parse_output(req, retained, None)
            checks = {
                "direct": direct[1],
                "worker_reparse": reparse[1],
            }
            if kind == "verifier":
                progress = read_review_progress(log, final=True)
                checks["snapshot"] = progress.report if progress.report_is_current else None
        if expected is not None:
            self.assertEqual(direct[0], "parent")
            self.assertEqual(parent, "parent")
        for path, actual in checks.items():
            with self.subTest(kind=kind, path=path):
                self.assertEqual(actual, expected)


class MessageContractTableTests(_PathMixin, unittest.TestCase):
    def test_message_contract_matrix_and_generated_fragments(self):
        for kind, payload in PAYLOADS.items():
            report = json.dumps(payload, separators=(",", ":"))
            rejected_wrapper = f"[undefined, {report}]"
            nested_wrapper = f"[undefined, [undefined, {report}]]"
            malformed_error_wrapper = (
                '[undefined, {"is_error": true, "message": "request failed"}]'
            )
            numbered = f"Checked [1. {{path}}]\n{report}"
            cases = [
                ("truncated_error_one_piece", [
                    _start(), _text(TRUNCATED_ERROR, part_id="p1", structured=payload),
                    _finish()], None),
                ("truncated_error_split", [
                    _start(),
                    _text(TRUNCATED_ERROR[:20], part_id="p1", structured=payload),
                    _text(TRUNCATED_ERROR[20:], part_id="p2"), _finish()], None),
                ("complete_error", [
                    _start(),
                    _text('{"is_error": true, "message": "request failed"}',
                          part_id="p1", structured=payload), _finish()], None),
                ("normal_one_piece", [
                    _start(), _text(report, part_id="p1"), _finish()], payload),
                ("normal_split", [
                    _start(),
                    _text(report[:len(report) // 2], part_id="p1"),
                    _text(report[len(report) // 2:], part_id="p2"), _finish()], payload),
                ("malformed_array_wrapper", [
                    _start(), _text(rejected_wrapper, part_id="w1"), _finish()], None),
                ("malformed_nested_wrapper", [
                    _start(), _text(nested_wrapper, part_id="w1"), _finish()], None),
                ("malformed_error_wrapper", [
                    _start(), _text(malformed_error_wrapper, part_id="w1",
                                    structured=payload), _finish()], None),
                ("malformed_wrapper_split", [
                    _start(),
                    _text(rejected_wrapper[:24], part_id="w1", structured=payload),
                    _text(rejected_wrapper[24:], part_id="w2"), _finish()], None),
                ("valid_array_wrapper", [
                    _start(), _text(f"[true, {report}]", part_id="w1"), _finish()], None),
                ("numbered_prose_before_report", [
                    _start(), _text(numbered, part_id="w1"), _finish()], payload),
                ("numbered_plain_prose_before_report", [
                    _start(), _text(f"Checked [1. 설명]\n{report}", part_id="w1"),
                    _finish()], payload),
                ("numbered_prose_without_report", [
                    _start(), _text("Checked [1. {path}]\nNo report.", part_id="w1"),
                    _finish()], None),
                ("numbered_error_object_wrapper_before_report", [
                    _start(),
                    _text('[1. {"is_error": true, "message": "request failed"}]\n' + report,
                          part_id="w1"),
                    _finish()], None),
                ("numbered_status_object_wrapper_before_report", [
                    _start(),
                    _text('[2: {"status": "error", "message": "request failed"}]\n' + report,
                          part_id="w1"),
                    _finish()], None),
                ("numbered_embedded_report_wrapper", [
                    _start(), _text(f"[1. {report}]", part_id="w1"), _finish()], None),
                ("numbered_embedded_report_then_following_report", [
                    _start(), _text(f"[1. {report}]\n{report}", part_id="w1"), _finish()], None),
                ("numbered_wrapper_then_following_text_report", [
                    _start(),
                    _text('[1. {"is_error": true, "message": "request failed"}]',
                          mid="m", part_id="p1"),
                    _text(report, mid="m", part_id="p2"), _finish("m")], None),
                ("late_pass_after_reject_no_parent_start", [
                    _start(),
                    _text('{"is_error": true, "message": "request failed"}',
                          mid="A", part_id="a0"),
                    _finish("B"), _text(report, mid="A", part_id="a1"), _finish("A")],
                 None),
                ("late_pass_after_reject_with_parent_start", [
                    _start(),
                    _text('{"is_error": true, "message": "request failed"}',
                          mid="A", part_id="a0"),
                    _finish("B"), _start(), _text(report, mid="A", part_id="a1"),
                    _finish("A")], payload),
                ("late_pass_after_reject_no_other_finish", [
                    _start(),
                    _text('{"is_error": true, "message": "request failed"}',
                          mid="A", part_id="a0"),
                    _text(report, mid="A", part_id="a1"), _finish("A")], None),
                ("superseded_message_revival", [
                    _start(),
                    _text(report, mid="m1", part_id="p1"),
                    _text(json.dumps(dict(payload, verdict="fail")), mid="m2", part_id="p2")
                    if kind == "verifier" else
                    _text(json.dumps(dict(payload, status="failed")), mid="m2", part_id="p2"),
                    _finish("m1"),
                    _text(report, mid="m1", part_id="p3"), _finish("m1")], None),
                ("superseded_message_new_parent_step", [
                    _start(),
                    _text(report, mid="m1", part_id="p1"),
                    _text(report, mid="m2", part_id="p2"),
                    _finish("m1"), _start(),
                    _text(report, mid="m1", part_id="p3"), _finish("m1")], payload),
                ("rejected_then_completed_then_delayed_reject", [
                    _start(),
                    _text('{"is_error": true, "message": "request failed"}',
                          mid="A", part_id="a0"),
                    _text(report, mid="B", part_id="b0"), _finish("B"),
                    _text(report, mid="A", part_id="a1"), _finish("A")], None),
                ("rejected_then_completed_new_parent_step", [
                    _start(),
                    _text('{"is_error": true, "message": "request failed"}',
                          mid="A", part_id="a0"),
                    _text(report, mid="B", part_id="b0"), _finish("B"),
                    _start(), _text(report, mid="A", part_id="a1"), _finish("A")],
                 payload),
                ("completed_same_message_reuse", [
                    _start(), _text(report, mid="m", part_id="p1"), _finish("m"),
                    _text(report, mid="m", part_id="p2"), _finish("m")], payload),
            ]
            for name, events, expected in cases:
                with self.subTest(kind=kind, case=name):
                    self.evaluate(events, kind, expected)

            # Fragment boundaries outside the midpoint have identical outcomes.
            fragment_texts = [
                (TRUNCATED_ERROR, None),
                (rejected_wrapper, None),
                (numbered, payload),
                (report, payload),
            ]
            for text, expected in fragment_texts:
                points = (1, 8, len(text) // 3, len(text) // 2, len(text) - 1)
                pieces = _split(text, points)
                events = [_start()]
                for idx, piece in enumerate(pieces):
                    events.append(_text(
                        piece, mid="m", part_id=f"p{idx}",
                        structured=payload if (expected is None and idx == 0
                                               and text is TRUNCATED_ERROR) else None,
                    ))
                events.append(_finish("m"))
                with self.subTest(kind=kind, fragments=text[:18]):
                    self.evaluate(events, kind, expected)

    def test_truncated_error_quota_diagnostic_is_preserved(self):
        for kind in ("worker", "verifier"):
            events = [
                _start(),
                _text(TRUNCATED_QUOTA, part_id="p1", structured=PAYLOADS[kind]),
                _finish(),
            ]
            raw = "".join(json.dumps(event) + "\n" for event in events)
            with tempfile.TemporaryDirectory() as tmp:
                log = Path(tmp) / "events.jsonl"
                log.write_text(raw, encoding="utf-8")
                _, retained, failure = worker_output(log)
            self.assertIsNone(OpencodeAdapter().parse_output(_request(kind), raw, None)[1])
            self.assertEqual(retained, "")
            self.assertIn("429", failure or "")
            if kind == "verifier":
                with tempfile.TemporaryDirectory() as tmp:
                    log = Path(tmp) / "events.jsonl"
                    log.write_text(raw, encoding="utf-8")
                    progress = read_review_progress(log, final=True)
                self.assertFalse(progress.report_is_current)
                self.assertIn("429", progress.provider_error or "")


class OverflowAttributionTableTests(unittest.TestCase):
    @staticmethod
    def _filler(count):
        line = json.dumps({
            "type": "text", "sessionID": "parent",
            "part": {"messageID": "f", "text": "x" * 1000},
        }) + "\n"
        return line * max(1, count // len(line))

    def test_loss_gap_parent_attribution_and_signal_preservation(self):
        parent_start = {"type": "step_start", "sessionID": "parent"}
        child_start = {"type": "step_start", "sessionID": "child"}
        child_error = {"type": "error", "sessionID": "child", "message": "HTTP 429 child"}
        parent_error = {"type": "error", "sessionID": "parent", "message": "HTTP 429 parent"}
        gap_parent_unknown = (
            self._filler(300_000)
            + json.dumps(parent_start) + "\n"
            + self._filler(300_000)
            + json.dumps(child_start) + "\n"
            + json.dumps(child_error) + "\n"
        )
        parent_before_gap = (
            json.dumps(parent_start) + "\n"
            + self._filler(600_000)
            + json.dumps(child_start) + "\n"
            + json.dumps(child_error) + "\n"
        )
        parent_quota_tail = (
            json.dumps(parent_start) + "\n"
            + self._filler(600_000)
            + json.dumps(parent_error) + "\n"
        )
        cases = [
            ("unknown_gap_child_ignored", gap_parent_unknown, None,
             None, None),
            ("resumed_parent_child_ignored", gap_parent_unknown, "parent",
             "parent", None),
            ("known_parent_child_ignored", parent_before_gap, None,
             "parent", None),
            ("known_parent_quota_preserved", parent_quota_tail, None,
             "parent", "429 parent"),
        ]
        for label, payload, resume, expected_session, error_marker in cases:
            with self.subTest(case=label), tempfile.TemporaryDirectory() as tmp:
                log = Path(tmp) / "log"
                log.write_text(payload, encoding="utf-8")
                with patch("omb_runner.adapters.opencode.EGM_LOG_LIMIT", 1):
                    progress = read_review_progress(
                        log, final=True, resume_session_id=resume)
                self.assertEqual(progress.session_id, expected_session)
                if error_marker is None:
                    self.assertNotIn("429", progress.provider_error or "")
                else:
                    self.assertIn(error_marker, progress.provider_error or "")
                self.assertNotIn("child", progress.provider_error or "")


class RecordValidationParityTests(unittest.TestCase):
    def _records(self):
        # Zero (or no runtime API) leaves both record paths unlimited.
        # In that case 4300 is only a sample length, not a rejection threshold.
        limit = getattr(sys, "get_int_max_str_digits", lambda: 0)()
        digits = limit or 4300
        pad = "p" * 600
        def make_with_value(value):
            return (
                '{"sessionID":"child","type":"text","pad":"' + pad
                + '","x":' + value + '}'
            )
        def nested(depth):
            return make_with_value("[" * depth + "]" * depth)
        records = [
            ("int_128", make_with_value("1" * 128), True),
            ("int_129", make_with_value("1" * 129), True),
            ("int_limit", make_with_value("1" * digits), True),
            ("int_over_limit", make_with_value("1" * (digits + 1)), limit == 0),
            ("depth_limit_ok", nested(_MAX_SKIP_DEPTH - 1), True),
            ("depth_over_limit", nested(_MAX_SKIP_DEPTH), False),
            ("broken_quote", '{"sessionID":"child","type":"text","pad":"' + pad + '\\q"}', False),
            ("broken_trailing_comma",
             '{"sessionID":"child","type":"text","meta":{"a":1,},"pad":"' + pad + '"}', False),
        ]
        return records

    def test_small_and_oversized_record_validation_match(self):
        for label, record, valid in self._records():
            raw = (record + "\n").encode("utf-8")
            with self.subTest(case=label):
                if valid:
                    event = decode_event_line(raw)
                    self.assertIsInstance(event, dict)
                    self.assertEqual(event.get("sessionID"), "child")
                else:
                    with self.assertRaises((ValueError, UnicodeError, RecursionError)):
                        decode_event_line(raw)
                self.assertIs(is_child_line(record.encode("utf-8"), "parent"), valid)

    def test_completed_parent_report_preserved_by_valid_child_records(self):
        start = {"type": "step_start", "sessionID": "parent"}
        body = {
            "type": "text", "sessionID": "parent",
            "part": {"messageID": "m", "text": json.dumps(VERIFIER)},
        }
        finish = {
            "type": "step_finish", "sessionID": "parent",
            "part": {"messageID": "m", "reason": "stop"},
        }
        prefix = "".join(json.dumps(event) + "\n" for event in (start, body, finish))
        for label, record, valid in self._records():
            line = record + "\n"
            if len(record) <= 512:
                continue
            small_limit = len(record) + 100
            oversized_limit = 512
            outcomes = []
            for limit in (small_limit, oversized_limit):
                with self.subTest(case=label, limit=limit), \
                        tempfile.TemporaryDirectory() as tmp, \
                        patch("omb_runner.adapters.opencode.EGM_EVENT_LIMIT", limit):
                    log = Path(tmp) / "log"
                    log.write_text(prefix + line, encoding="utf-8")
                    progress = read_review_progress(log, final=True)
                    outcomes.append(
                        (progress.report_is_current and progress.report == VERIFIER,
                         progress.provider_error)
                    )
            self.assertEqual(outcomes[0], outcomes[1], label)
            if valid:
                self.assertTrue(outcomes[0][0], label)
                self.assertIsNone(outcomes[0][1], label)
            else:
                self.assertFalse(outcomes[0][0], label)


@unittest.skipUnless(
    hasattr(sys, "get_int_max_str_digits") and hasattr(sys, "set_int_max_str_digits"),
    "runtime integer digit limit API is unavailable",
)
class RuntimeIntLimitParityTests(unittest.TestCase):
    def setUp(self):
        self.previous_limit = sys.get_int_max_str_digits()
        self.addCleanup(sys.set_int_max_str_digits, self.previous_limit)

    @contextmanager
    def _limit(self, value):
        previous = sys.get_int_max_str_digits()
        sys.set_int_max_str_digits(value)
        try:
            yield
        finally:
            sys.set_int_max_str_digits(previous)

    @staticmethod
    def _record(value, pad_len=600):
        return (
            '{"sessionID":"child","type":"text","pad":"' + "p" * pad_len
            + '","x":' + value + '}'
        )

    @staticmethod
    def _report_prefix():
        start = {"type": "step_start", "sessionID": "parent"}
        body = {
            "type": "text", "sessionID": "parent",
            "part": {"messageID": "m", "text": json.dumps(VERIFIER)},
        }
        finish = {
            "type": "step_finish", "sessionID": "parent",
            "part": {"messageID": "m", "reason": "stop"},
        }
        return "".join(json.dumps(event) + "\n" for event in (start, body, finish))

    def _assert_record_parity(self, record, valid, *, check_paths=True):
        raw = (record + "\n").encode("utf-8")
        if valid:
            event = decode_event_line(raw)
            self.assertEqual(event.get("sessionID"), "child")
        else:
            with self.assertRaises((ValueError, UnicodeError, RecursionError)):
                decode_event_line(raw)
        self.assertIs(is_child_line(record.encode("utf-8"), "parent"), valid)
        if not check_paths:
            return
        prefix = self._report_prefix()
        outcomes = []
        for limit in (len(record) + 100, 512):
            with self.subTest(limit=limit), tempfile.TemporaryDirectory() as tmp, \
                    patch("omb_runner.adapters.opencode.EGM_EVENT_LIMIT", limit):
                log = Path(tmp) / "log"
                log.write_text(prefix + record + "\n", encoding="utf-8")
                progress = read_review_progress(log, final=True)
                outcomes.append(
                    (progress.report_is_current and progress.report == VERIFIER,
                     progress.provider_error)
                )
        self.assertEqual(outcomes[0], outcomes[1])
        if valid:
            self.assertTrue(outcomes[0][0])
            self.assertIsNone(outcomes[0][1])
        else:
            self.assertFalse(outcomes[0][0])

    def test_runtime_int_limit_boundaries_match_small_and_oversized_paths(self):
        cases = [
            ("positive_before_limit", "1" * 639, True),
            ("positive_at_limit", "1" * 640, True),
            ("positive_after_limit", "1" * 641, False),
            ("negative_before_limit", "-" + "1" * 639, True),
            ("negative_at_limit", "-" + "1" * 640, True),
            ("negative_after_limit", "-" + "1" * 641, False),
        ]
        with self._limit(640):
            for label, value, valid in cases:
                with self.subTest(case=label):
                    self._assert_record_parity(self._record(value), valid)

    def test_runtime_int_limit_release_and_restore(self):
        with self._limit(640):
            with self.assertRaises((ValueError, UnicodeError, RecursionError)):
                decode_event_line((self._record("1" * 641) + "\n").encode("utf-8"))
            self.assertFalse(is_child_line(self._record("1" * 641).encode("utf-8"), "parent"))
        self.assertEqual(sys.get_int_max_str_digits(), self.previous_limit)
        with self._limit(0):
            self._assert_record_parity(self._record("9" * 641), True)
        self.assertEqual(sys.get_int_max_str_digits(), self.previous_limit)
        restored = sys.get_int_max_str_digits()
        self.assertEqual(restored, self.previous_limit)
        probe = 641 if restored == 0 or restored >= 641 else restored
        self._assert_record_parity(self._record("1" * probe), True, check_paths=False)


if __name__ == "__main__":
    unittest.main()
