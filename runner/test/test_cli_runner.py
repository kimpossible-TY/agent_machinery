from datetime import datetime
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

from omb_runner.adapters import CliRequest
from omb_runner.cli_runner import EGM_DEADLINE_FAIL, EGM_DEADLINE_UNVERIFIED, EGM_REPORT_READY, parse_retry_after_sec, run_cli
from omb_runner.config import RunnerConfig


def _write_exec(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable} -B\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return str(path)


class CliRunnerTests(IsolatedRunnerTestCase):
    def test_codex_mcp_warning_cannot_demote_a_failed_verifiers_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            req = CliRequest(run_id="warning", step_name="review", repo_root=str(root),
                             executor="codex", model="test", effort=None, prompt="check",
                             result_kind="verifier", read_only=True)
            for message, expected in (("review stopped", "nonzero_exit"),
                                      ("authentication failed", "auth_error"),
                                      ("429 Retry-After: 12", "quota_429")):
                with self.subTest(message=message):
                    binary = _write_exec(root / "codex", f"""
import json, sys
print("2027-01-01T10:00:00Z WARN codex_mcp_startup: MCP server unavailable authentication required", file=sys.stderr)
print("WARN codex_mcp::rmcp_client: MCP startup failed: session has expired", file=sys.stderr)
print(json.dumps(dict(type="turn.failed", error=dict(message={message!r}))))
sys.exit(1)
""")
                    result = run_cli(req, RunnerConfig(state_dir=root / "state", codex_bin=binary))
                    self.assertEqual(result.status, expected)
                    self.assertNotEqual(result.exit_code, 0)
                    self.assertIn("MCP server", Path(result.stderr_log_path).read_text())

    def test_large_codex_stream_keeps_session_from_thread_start(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = _write_exec(root / "codex", """
import json
print(json.dumps(dict(type="thread.started", thread_id="original")))
print(json.dumps(dict(type="tool", output="x" * 4096)))
""")
            cfg = RunnerConfig(state_dir=root / "state", codex_bin=binary)
            req = CliRequest(run_id="large", step_name="exec", repo_root=str(root),
                             executor="codex", model="test", effort=None, prompt="work")
            with patch("omb_runner.cli_runner.MAX_PARSE_STDOUT_BYTES", 1024):
                result = run_cli(req, cfg)
            self.assertEqual(result.session_id, "original")

    def test_single_error_record_uses_current_diagnostic_for_verifier(self):
        error = dict(status="error", message="authentication failed",
                     metadata={"previous_error": "HTTP 429 quota exceeded"})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for payload in (error, [error]):
                with self.subTest(payload=payload):
                    event = json.dumps(dict(type="text", part={"text": payload}))
                    mock = _write_exec(root / "opencode", f"print({event!r})\nraise SystemExit(1)\n")
                    req = CliRequest(run_id="error", step_name="verify", repo_root=str(root),
                                     executor="opencode", model="test/model", effort=None, prompt="verify",
                                     result_kind="verifier", read_only=True)
                    result = run_cli(req, RunnerConfig(state_dir=root / "state", opencode_bin=mock))
                    self.assertEqual(result.status, "auth_error", result)

    def test_repeated_attempt_without_final_message_cannot_reuse_verdict(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            verdict = dict(role="code-reviewer", verdict="pass", checked_sha="a" * 40,
                           findings=[], evidence=[], unverified_items=[], next_action=None)
            mock = _write_exec(root / "codex", f"""
import json, sys
from pathlib import Path
first = not Path("seen").exists()
if first:
    Path("seen").touch()
    Path(sys.argv[sys.argv.index("-o") + 1]).write_text(json.dumps({verdict!r}))
print(json.dumps(dict(type="thread.started", thread_id="first" if first else "second")))
""")
            cfg = RunnerConfig(state_dir=root / "state", codex_bin=mock)
            req = CliRequest(run_id="same", step_name="verify", repo_root=str(root),
                             executor="codex", model="test", effort=None, prompt="verify",
                             result_kind="verifier", read_only=True)
            first = run_cli(req, cfg)
            self.assertEqual(first.status, "ok", first)
            second = run_cli(req, cfg)
            self.assertEqual(second.session_id, "second")
            self.assertEqual(second.status, "invalid_output", second)
            self.assertIsNone(second.structured_output)
            self.assertNotEqual(first.stdout_log_path, second.stdout_log_path)
            self.assertIn('"first"', Path(first.stdout_log_path).read_text())
            self.assertIn('"second"', Path(second.stdout_log_path).read_text())

    def test_oversize_review_snapshot_is_not_parsed(self):
        from omb_runner.adapters.opencode import read_review_progress
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "log"
            path.write_text(json.dumps({"type": "step_start", "sessionID": "parent"}) + "\n")
            with path.open("a") as stream:
                stream.write('{"type":')
            # Invalid/truncated lines keep the established parent attribution
            # so child-session diagnostics remain filterable downstream.
            self.assertEqual(read_review_progress(path, final=True).session_id, "parent")
            with patch("omb_runner.adapters.opencode.EGM_EVENT_LIMIT", 8):
                self.assertIsNone(read_review_progress(path).session_id)

    def test_cumulative_output_limit_preserves_final_unterminated_quota_error(self):
        from omb_runner.adapters.opencode import read_review_progress
        events = [{"type": "step_start"}, *[{"type": "text", "part": {"text": "x" * 150,
                  "messageID": "m"}} for _ in range(4)], {"type": "error", "message": "429"}]
        with tempfile.TemporaryDirectory() as root, patch("omb_runner.adapters.opencode.EGM_EVENT_LIMIT", 512):
            path = Path(root) / "log"
            path.write_text("\n".join(json.dumps(dict(e, sessionID="parent")) for e in events))
            progress = read_review_progress(path, final=True)
            self.assertIn("429", progress.provider_error)
            self.assertIsNone(progress.report)
            self.assertIsNone(read_review_progress(path).provider_error)

    def test_lone_startup_error_without_parent_is_preserved_like_worker(self):
        # Shared startup-attribution rule: with no step_start ever, the
        # lone error's session is the startup session (worker_output
        # preserves it), so the reviewer path must surface the 429 too.
        # Child attribution only applies once a parent step_start exists.
        from omb_runner.adapters.opencode import read_review_progress
        with tempfile.TemporaryDirectory() as root, patch("omb_runner.adapters.opencode.EGM_LOG_LIMIT", 1):
            path = Path(root) / "log"
            path.write_text(json.dumps({"type": "error", "sessionID": "child", "message": "429"}))
            self.assertIn("429", read_review_progress(path, final=True).provider_error)
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "log"
            path.write_text(json.dumps({"type": "error", "sessionID": "child", "error": {"message": "429"}}))
            self.assertIn("429", read_review_progress(path, final=True).provider_error)
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "log"
            events = [{"type": "error", "sessionID": "child", "message": "429"},
                      {"type": "step_start", "sessionID": "parent"}]
            path.write_text("".join(json.dumps(e) + "\n" for e in events))
            self.assertIsNone(read_review_progress(path, final=True).provider_error)

    def test_overflow_only_recovers_parent_provider_error(self):
        from omb_runner.adapters.opencode import read_review_progress
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "log"
            events = [{"type": "step_start", "sessionID": "parent"},
                      {"type": "error", "sessionID": "parent", "message": "429"},
                      {"type": "error", "sessionID": "child", "message": "401"}]
            path.write_text("".join(json.dumps(e) + "\n" for e in events))
            complete = path.read_bytes()
            path.write_bytes(complete.splitlines(keepends=True)[0] + complete.splitlines()[1])
            self.assertIn("429", read_review_progress(path, final=True).provider_error)
            self.assertIsNone(read_review_progress(path).provider_error)
            path.write_bytes(complete)
            with path.open("a") as stream:
                stream.write('{"type":')
            progress = read_review_progress(path, final=True)
            self.assertIn("429", progress.provider_error)
            self.assertEqual(progress.session_id, "parent")
            self.assertIsNone(progress.report)
            path.write_text("banner\n" + path.read_text())
            progress = read_review_progress(path, final=True)
            self.assertIn("429", progress.provider_error)
            self.assertEqual(progress.session_id, "parent")
            self.assertIsNone(progress.report)
            for limit in ("EGM_LOG_LIMIT", "EGM_RECORD_LIMIT"):
                with patch("omb_runner.adapters.opencode." + limit, 1):
                    progress = read_review_progress(path, final=True)
                    self.assertIn("429", progress.provider_error)
                    self.assertEqual(progress.session_id, "parent")
                    self.assertIsNone(progress.report)

    def test_overflow_recovers_parent_error_beyond_opening_window_without_promoting_others(self):
        from omb_runner.adapters.opencode import read_review_progress
        start = {"type": "step_start", "sessionID": "parent"}
        events = [
            {"type": "error", "sessionID": "child", "message": "CHILDERR 401"},
            {"type": "error", "message": "UNATTRMARK 402"},
        ]
        # Unattributed padding pushes the parent-attributed error and the
        # first step_start beyond the 256 KiB opening window.
        events += [{"type": "retry", "message": "pad"}] * 9000
        events += [
            {"type": "error", "sessionID": "parent", "message": "PARENTERR 429 after256k"},
            start,
        ]
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "log"
            path.write_text("".join(json.dumps(e) + "\n" for e in events))
            self.assertGreater(path.stat().st_size, 256 * 1024)
            with patch("omb_runner.adapters.opencode.EGM_LOG_LIMIT", 1):
                progress = read_review_progress(path, final=True)
        self.assertEqual(progress.session_id, "parent")
        self.assertIn("PARENTERR", progress.provider_error or "")
        self.assertNotIn("CHILDERR", progress.provider_error or "")
        # The 9000 unattributed pads evict UNATTRMARK from the bounded
        # early-diagnostic buffer (diagnostic cap), independent of the
        # unified promotion rule covered in test_opencode_stream.
        self.assertNotIn("UNATTRMARK", progress.provider_error or "")

    def test_can_keep_egm_failure_returns_bool_for_empty_sets(self):
        from omb_runner.adapters.opencode import OpenCodeReviewProgress
        from omb_runner.cli_runner import _can_keep_egm_failure
        req = CliRequest(run_id="r", step_name="s", repo_root=".", executor="opencode",
                         model="opencode/test", effort="default", prompt="t",
                         egm_checked_sha="x")
        result = _can_keep_egm_failure(req, OpenCodeReviewProgress(), None)
        self.assertIs(result, False)

    def test_review_requires_matching_top_level_message_and_parent(self):
        from omb_runner.adapters.opencode import read_review_progress
        from omb_runner.opencode_stream import worker_output
        report = {"verdict": "pass"}
        start = {"type": "step_start", "sessionID": "parent"}
        text = dict(start, type="text", messageID="m", part={"text": json.dumps(report)})
        finish = dict(start, type="step_finish", messageID="m", reason="stop")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            for event in (finish, dict(finish, part={"reason": "stop"})):
                path.write_text("".join(json.dumps(e) + "\n" for e in (start, text, event)))
                self.assertEqual(read_review_progress(path, final=True).report, report)
                self.assertIsNone(worker_output(path)[2])
            for event in (dict(finish, sessionID="child"), dict(finish, messageID="other"),
                          dict(finish, reason="tool-calls"), dict(finish, part={"messageID": "x", "reason": "stop"})):
                path.write_text("".join(json.dumps(e) + "\n" for e in (start, text, event)))
                self.assertIsNone(read_review_progress(path, final=True).report)

    def test_non_response_events_cannot_supply_a_completed_worker_result(self):
        from omb_runner.adapters.opencode import OpencodeAdapter, read_review_progress
        from omb_runner.opencode_stream import worker_output

        example = {"status": "completed", "changed_files": [], "commit_sha": None,
                   "test_summary": "example", "remaining_issues": [], "question": None}
        start = {"type": "step_start", "sessionID": "parent"}
        retry = dict(start, type="retry", message="HTTP 429")
        finish = dict(start, type="step_finish", part={"messageID": "m", "reason": "stop"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events"
            req = CliRequest(run_id="r", step_name="work", repo_root=tmp, executor="opencode",
                             model="opencode/test", effort="default", prompt="test")
            for kind in ("reasoning", "thinking", "patch", "synthetic", [], {"bad": True}):
                with self.subTest(kind=kind):
                    event = dict(start, type=kind, part={"messageID": "m", "text": json.dumps(example)})
                    path.write_text("".join(json.dumps(e) + "\n" for e in (start, retry, event, finish)))
                    progress = read_review_progress(path, final=True)
                    self.assertFalse(progress.report_is_current)
                    self.assertIn("429", progress.provider_error or "")
                    parent, output, failure = worker_output(path)
                    self.assertEqual(parent, "parent")
                    self.assertIsNone(OpencodeAdapter().parse_output(req, output, None)[1])
                    self.assertIn("429", failure or "")
            event = dict(start, type="text", part={"messageID": "m", "text": json.dumps(example)})
            path.write_text("".join(json.dumps(e) + "\n" for e in (start, retry, event, finish)))
            _, output, failure = worker_output(path)
            self.assertIsNone(failure)
            self.assertEqual(OpencodeAdapter().parse_output(req, output, None)[1], example)

    def test_opencode_error_envelopes_fail_closed_on_every_path(self):
        """Regression [opencode-error-envelope]: is_error/status=error envelopes
        must never be unwrapped, in single, trailing, or diagnostic paths."""
        from omb_runner.adapters.opencode import OpencodeAdapter, read_review_progress
        from omb_runner.opencode_stream import worker_output
        from omb_runner.opencode_stream import plain_diagnostics
        from omb_runner.provider_diagnostics import provider_failure

        worker = {"status": "completed", "changed_files": [], "commit_sha": None,
                  "test_summary": "done", "remaining_issues": [], "question": None}
        req = CliRequest(run_id="r", step_name="work", repo_root=".", executor="opencode",
                         model="opencode/test", effort="default", prompt="test")
        adapter = OpencodeAdapter()
        for envelope in ({"is_error": True, "result": worker},
                         {"status": "error", "result": worker},
                         {"is_error": True, "result": json.dumps(worker)}):
            with self.subTest(envelope=envelope):
                self.assertIsNone(adapter.parse_output(req, json.dumps(envelope), None)[1])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events"
            start = {"type": "step_start", "sessionID": "parent"}
            text = dict(start, type="text", part={"messageID": "m", "text": json.dumps(worker)})
            finish = dict(start, type="step_finish", part={"messageID": "m", "reason": "stop"})
            # Trailing sessionless error envelope after a stop finish.
            path.write_text("".join(json.dumps(e) + "\n" for e in (
                start, text, finish, {"is_error": True, "result": "aborted"})))
            parent, output, failure = worker_output(path)
            self.assertEqual(parent, "parent")
            self.assertIsNotNone(failure)
            self.assertIn("aborted", failure)
            self.assertIsNone(adapter.parse_output(req, output, None)[1])
            # Single-object quota/auth envelopes are diagnostics, not legacy ok.
            for envelope, marker in (({"is_error": True, "result": "429 Retry-After: 30"}, "429"),
                                     ({"status": "error", "detail": "unauthorized"}, "unauthorized")):
                path.write_text(json.dumps(envelope))
                _, output, failure = worker_output(path, failed=True)
                self.assertEqual(output, "")
                self.assertIn(marker, failure or "")
                self.assertIn(marker, plain_diagnostics(json.dumps(envelope)))
                self.assertIsNotNone(provider_failure(plain_diagnostics(json.dumps(envelope))))
            # Verifier progress: an error envelope event invalidates a current report.
            report = {"verdict": "pass"}
            vtext = dict(start, type="text", part={"messageID": "m", "text": json.dumps(report)})
            path.write_text("".join(json.dumps(e) + "\n" for e in (
                start, vtext, finish, dict(start, is_error=True, result="boom"))))
            progress = read_review_progress(path, final=True, failed=True)
            self.assertFalse(progress.report_is_current)
            self.assertIn("boom", progress.provider_error or "")

    def test_opencode_terminal_reset_and_bare_finish_parity(self):
        """Regression [opencode-terminal-reset]/[opencode-step-protocol]:
        malformed text, post-stop reasoning, and bare step_finish behave
        identically across worker, verifier-progress, and envelope parsers."""
        from omb_runner.adapters.opencode import OpencodeAdapter, read_review_progress
        from omb_runner.opencode_stream import worker_output

        worker = {"status": "completed", "changed_files": [], "commit_sha": None,
                  "test_summary": "done", "remaining_issues": [], "question": None}
        report = {"verdict": "pass"}
        req = CliRequest(run_id="r", step_name="work", repo_root=".", executor="opencode",
                         model="opencode/test", effort="default", prompt="test")
        adapter = OpencodeAdapter()
        start = {"type": "step_start", "sessionID": "s1"}
        wtext = dict(start, type="text", part={"messageID": "m1", "text": json.dumps(worker)})
        wfinish = dict(start, type="step_finish", part={"messageID": "m1", "reason": "stop"})
        # Envelope parser: trailing breakers after stop must clear the result.
        for name, trailing in (
            ("tool_call", dict(start, type="tool_call", part={"tool": "bash"})),
            ("tool_result", dict(start, type="tool_result", part={"output": "ok"})),
            ("assistant", dict(start, type="assistant", text="incomplete")),
            ("turn_failed", dict(start, type="turn.failed")),
            ("post_stop_reasoning", dict(start, type="reasoning", part={"text": "reconsidering"})),
            ("post_stop_thinking", dict(start, type="thinking", part={"text": "reconsidering"})),
            ("malformed_text", dict(start, type="text", part={"messageID": "m2"})),
        ):
            with self.subTest(envelope_trailing=name):
                stream = "\n".join(json.dumps(e) for e in (start, wtext, wfinish, trailing))
                self.assertIsNone(adapter.parse_output(req, stream, None)[1])
        # In-step reasoning before text still succeeds.
        stream = "\n".join(json.dumps(e) for e in (
            start, dict(start, type="reasoning", part={"text": "checking"}), wtext, wfinish))
        self.assertEqual(adapter.parse_output(req, stream, None)[1], worker)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events"
            vtext = dict(start, type="text", part={"messageID": "m1", "text": json.dumps(report)})
            # Malformed text after a completed report invalidates it.
            malformed = dict(start, type="text", part={"messageID": "m2"})
            path.write_text("".join(json.dumps(e) + "\n" for e in (start, vtext, wfinish, malformed)))
            progress = read_review_progress(path, final=True)
            self.assertFalse(progress.report_is_current)
            # Bare step_finish (no reason, no messageID) never completes,
            # with or without any legacy finish allowance.
            bare = {"type": "step_finish", "sessionID": "s1"}
            path.write_text("".join(json.dumps(e) + "\n" for e in (start, vtext, bare)))
            progress = read_review_progress(path, final=True)
            self.assertIsNone(progress.report)
            self.assertFalse(progress.report_is_current)
            # Worker: post-stop reasoning/thinking invalidates completion.
            for kind in ("reasoning", "thinking"):
                with self.subTest(worker_post_stop=kind):
                    path.write_text("".join(json.dumps(e) + "\n" for e in (
                        start, wtext, wfinish, dict(start, type=kind, part={"text": "again"}))))
                    _, output, failure = worker_output(path)
                    self.assertIsNotNone(failure)
                    self.assertIsNone(adapter.parse_output(req, output, None)[1])
            # Worker prose-wrapped / bracketed report extraction via verifier path.
            for wrapped in (f"[code-reviewer] summary:\n{json.dumps(report)}",
                            f"{json.dumps(report)}\n[done]",
                            f"Checked {{foo}}:\n{json.dumps(report)}"):
                with self.subTest(wrapped=wrapped[:20]):
                    ptext = dict(start, type="text", part={"messageID": "m1", "text": wrapped})
                    path.write_text("".join(json.dumps(e) + "\n" for e in (start, ptext, wfinish)))
                    self.assertEqual(read_review_progress(path, final=True).report, report)
            for rejected in (f"[{json.dumps(report)}]", f"{json.dumps(report)}{json.dumps(report)}"):
                ptext = dict(start, type="text", part={"messageID": "m1", "text": rejected})
                path.write_text("".join(json.dumps(e) + "\n" for e in (start, ptext, wfinish)))
                self.assertIsNone(read_review_progress(path, final=True).report)

    def test_opencode_surrogate_fields_sanitized_uniformly(self):
        """Regression [surrogate-sanitization-split]: every returned
        session/progress field is sanitized, and both extractors agree."""
        from omb_runner.adapters.base import extract_session_id_from_obj as base_extract
        from omb_runner.adapters.opencode import read_review_progress
        from omb_runner.opencode_stream import worker_output
        from omb_runner.opencode_stream import extract_session_id_from_obj as stream_extract

        lone = "ses-\ud800"
        self.assertEqual(base_extract({"sessionID": lone}), stream_extract({"sessionID": lone}))
        # Attribution compares raw ids (distinct lone surrogates must
        # not collapse); sanitization is asserted at the return
        # boundaries below (progress fields and worker parent).
        self.assertEqual(base_extract({"sessionID": lone}), lone)
        child = "child-\ud800"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events"
            start = {"type": "step_start", "sessionID": lone}
            wait = dict(start, type="background_wait",
                        jobs=[{"kind": "subagent", "id": child, "title": "check"}])
            launched = dict(start, type="tool_use", part={
                "tool": "subagent", "state": {"status": "completed",
                "input": {"description": "check"}, "metadata": {"metadata": {"sessionID": child}}}})
            err = dict(start, type="error", message="429 \ud800")
            text = dict(start, type="text", part={"messageID": "m-\ud800", "text": json.dumps({"verdict": "pass"})})
            finish = dict(start, type="step_finish", part={"messageID": "m-\ud800", "reason": "stop"})
            path.write_text("".join(json.dumps(e) + "\n" for e in (start, wait, launched, err, text, finish)))
            progress = read_review_progress(path, final=True)
            for value in (progress.session_id, progress.report_message_id,
                          progress.provider_error):
                self.assertNotIn("\ud800", value or "")
            self.assertNotIn("\ud800", "".join(progress.launched_jobs))
            self.assertNotIn("\ud800", "".join(progress.pending_at_report))
            # pending/launched keys must compare equal after sanitization.
            self.assertTrue(set(progress.launched_jobs) & progress.pending_at_report or progress.launched_jobs)
            parent, _, _ = worker_output(path)
            self.assertNotIn("\ud800", parent or "")
            self.assertEqual(parent, progress.session_id)
            # Without a finishing report, pending and launched keys must
            # still match each other exactly after sanitization.
            path.write_text("".join(json.dumps(e) + "\n" for e in (start, wait, launched)))
            progress = read_review_progress(path, final=True)
            self.assertEqual(set(progress.launched_jobs), progress.pending_at_report)

    def test_regression_explicit_null_message_id_never_completes(self):
        """BLOCKER [null-message-id]: explicit JSON null messageIDs on
        both text and finish must not match; missing ids still do."""
        from omb_runner.adapters.opencode import OpencodeAdapter, read_review_progress
        from omb_runner.opencode_stream import worker_output

        report = {"role": "code-reviewer", "verdict": "pass", "findings": [],
                  "checked_sha": "a", "evidence": ["ok"], "unverified_items": [], "next_action": None}
        worker = {"status": "completed", "changed_files": [], "commit_sha": None,
                  "test_summary": "done", "remaining_issues": [], "question": None}
        start = {"type": "step_start", "sessionID": "parent"}
        req_v = CliRequest(run_id="r", step_name="verify", repo_root=".", executor="opencode",
                           model="opencode/test", effort="default", prompt="t", result_kind="verifier")
        req_w = CliRequest(run_id="r", step_name="work", repo_root=".", executor="opencode",
                           model="opencode/test", effort="default", prompt="t")
        adapter = OpencodeAdapter()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            for payload, req in ((report, req_v), (worker, req_w)):
                null_text = dict(start, type="text", part={"messageID": None, "text": json.dumps(payload)})
                null_finish = dict(start, type="step_finish", part={"messageID": None, "reason": "stop"})
                stream = "\n".join(json.dumps(e) for e in (start, null_text, null_finish))
                with self.subTest(kind=req.result_kind, case="explicit-null"):
                    self.assertIsNone(adapter.parse_output(req, stream, None)[1])
                    path.write_text(stream + "\n")
                    self.assertIsNone(adapter.parse_output(req_w, worker_output(path)[1], None)[1])
                    self.assertIsNone(read_review_progress(path, final=True).report)
                # Missing ids on both sides keep the legacy compatibility.
                miss_text = dict(start, type="text", part={"text": json.dumps(payload)})
                miss_finish = dict(start, type="step_finish", part={"reason": "stop"})
                stream = "\n".join(json.dumps(e) for e in (start, miss_text, miss_finish))
                with self.subTest(kind=req.result_kind, case="missing"):
                    self.assertEqual(adapter.parse_output(req, stream, None)[1], payload)

    def test_regression_surrogate_session_ids_do_not_collide(self):
        """BLOCKER [parent-session-collision]: distinct lone-surrogate
        session ids must not collapse through sanitization; another
        session's step_finish cannot complete the parent's report."""
        from omb_runner.adapters.opencode import OpencodeAdapter
        from omb_runner.envelope import normalize_session_id

        report = {"role": "code-reviewer", "verdict": "pass", "findings": [],
                  "checked_sha": "a", "evidence": ["ok"], "unverified_items": [], "next_action": None}
        p_sid = "ses-\ud800"
        c_sid = "ses-\ud801"
        self.assertNotEqual(normalize_session_id(p_sid), normalize_session_id(c_sid))
        req = CliRequest(run_id="r", step_name="verify", repo_root=".", executor="opencode",
                         model="opencode/test", effort="default", prompt="t", result_kind="verifier")
        stream = "\n".join(json.dumps(e) for e in (
            {"type": "step_start", "sessionID": p_sid},
            {"type": "text", "sessionID": p_sid, "part": {"messageID": "m", "text": json.dumps(report)}},
            {"type": "step_finish", "sessionID": c_sid, "part": {"messageID": "m", "reason": "stop"}},
        ))
        self.assertIsNone(OpencodeAdapter().parse_output(req, stream, None)[1])

    def test_regression_nan_infinity_arrays_do_not_unwrap_objects(self):
        """BLOCKER [nested-json-result]: ``[NaN, {...}]`` /
        ``[Infinity, {...}]`` are object-bearing arrays and fail
        closed instead of adopting the nested report."""
        from omb_runner.adapters.opencode import OpencodeAdapter
        from omb_runner.opencode_stream import extract_single_json_object

        report = {"role": "code-reviewer", "verdict": "pass", "findings": [],
                  "checked_sha": "a", "evidence": ["ok"], "unverified_items": [], "next_action": None}
        for text in (f"[NaN, {json.dumps(report)}]", f"[Infinity, {json.dumps(report)}]",
                     f"[-Infinity, {json.dumps(report)}]"):
            with self.subTest(text=text[:12]):
                self.assertIsNone(extract_single_json_object(text))
        req = CliRequest(run_id="r", step_name="verify", repo_root=".", executor="opencode",
                         model="opencode/test", effort="default", prompt="t", result_kind="verifier")
        stream = "\n".join(json.dumps(e) for e in (
            {"type": "step_start", "sessionID": "parent"},
            {"type": "text", "sessionID": "parent",
             "part": {"messageID": "m", "text": f"[NaN, {json.dumps(report)}]"}},
            {"type": "step_finish", "sessionID": "parent", "part": {"messageID": "m", "reason": "stop"}},
        ))
        self.assertIsNone(OpencodeAdapter().parse_output(req, stream, None)[1])

    def test_regression_resumed_verifier_child_errors_not_attributed_to_parent(self):
        """BLOCKER [resumed-verifier-session-attribution]: a resumed
        verifier's single-envelope fallback and line diagnostics must
        not adopt a child session's pretty-printed quota envelope."""
        child_err = {"is_error": True, "sessionID": "ses_child",
                     "error": {"message": "HTTP 429 quota", "retry_after": 3600}}
        pretty = json.dumps(child_err, indent=2)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # (a) Single pretty-printed child envelope (fallback path).
            mock = _write_exec(root / "mock-opencode-a", f"print({pretty!r})\n")
            cfg = RunnerConfig(state_dir=root / "state-a", db_path=root / "state-a" / "r.sqlite3",
                               opencode_bin=mock)
            res = run_cli(CliRequest(
                run_id="r-child-a", step_name="verify", repo_root=str(root), executor="opencode",
                model="opencode/test", effort="default", prompt="review", read_only=True,
                result_kind="verifier", resume_session_id="ses_parent"), cfg)
            self.assertNotEqual(res.status, "quota_429")
            self.assertIsNone(res.retry_after_sec)
            # (b) Parent stream followed by pretty child envelope lines
            # (line-diagnostic path, no single-envelope fallback).
            start = json.dumps({"type": "step_start", "sessionID": "ses_parent"})
            mock = _write_exec(root / "mock-opencode-b", f"print({start!r})\nprint({pretty!r})\n")
            cfg = RunnerConfig(state_dir=root / "state-b", db_path=root / "state-b" / "r.sqlite3",
                               opencode_bin=mock)
            res = run_cli(CliRequest(
                run_id="r-child-b", step_name="verify", repo_root=str(root), executor="opencode",
                model="opencode/test", effort="default", prompt="review", read_only=True,
                result_kind="verifier", resume_session_id="ses_parent"), cfg)
            self.assertNotEqual(res.status, "quota_429")
            self.assertIsNone(res.retry_after_sec)

    def test_regression_structured_channel_errors_block_stale_results(self):
        """BLOCKER [structured-channel-policy-divergence]: truncated
        fenced error envelopes block lower channels; a result-channel
        error or metadata object with body text cannot erase a 429 in
        the worker; a data-only valid result is retained."""
        from omb_runner.adapters.opencode import OpencodeAdapter
        from omb_runner.opencode_stream import worker_output

        report = {"role": "code-reviewer", "verdict": "pass", "findings": [],
                  "checked_sha": "a", "evidence": ["ok"], "unverified_items": [], "next_action": None}
        worker = {"status": "completed", "changed_files": [], "commit_sha": None,
                  "test_summary": "done", "remaining_issues": [], "question": None}
        start = {"type": "step_start", "sessionID": "parent"}
        finish = dict(start, type="step_finish", part={"messageID": "m", "reason": "stop"})
        req_v = CliRequest(run_id="r", step_name="verify", repo_root=".", executor="opencode",
                           model="opencode/test", effort="default", prompt="t", result_kind="verifier")
        req_w = CliRequest(run_id="r", step_name="work", repo_root=".", executor="opencode",
                           model="opencode/test", effort="default", prompt="t")
        truncated = "```json\n{\"is_error\": true, \"error\": {\"message\": \"HTTP 429"
        text_ev = dict(start, type="text", structured_output=truncated,
                       part={"messageID": "m", "text": json.dumps(report)})
        stream = "\n".join(json.dumps(e) for e in (start, text_ev, finish))
        self.assertIsNone(OpencodeAdapter().parse_output(req_v, stream, None)[1])

        retry = dict(start, type="retry", error={"message": "HTTP 429 quota"})
        valid_text = dict(start, type="text", part={"messageID": "m", "text": json.dumps(worker)})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            # result-channel error arriving with body text keeps the 429.
            bad = dict(valid_text, result={"is_error": True, "error": "HTTP 429"})
            path.write_text("".join(json.dumps(e) + "\n" for e in (start, retry, bad, finish)))
            _, _, failure = worker_output(
                path, candidate_matches=lambda v: v == worker)
            self.assertIn("429", failure or "")
            # Metadata object + empty text does not clear the retry.
            meta = dict(start, type="text", data={"sessionID": "parent", "x": 1},
                        part={"messageID": "m", "text": ""})
            path.write_text("".join(json.dumps(e) + "\n" for e in (start, retry, meta, finish)))
            _, _, failure = worker_output(
                path, candidate_matches=lambda v: v == worker)
            self.assertIn("429", failure or "")
            # Data-only valid worker result is retained and certifies.
            data_only = dict(start, type="text", data=worker, part={"messageID": "m"})
            path.write_text("".join(json.dumps(e) + "\n" for e in (start, data_only, finish)))
            _, output, failure = worker_output(path)
            self.assertIsNone(failure)
            self.assertEqual(OpencodeAdapter().parse_output(req_w, output, None)[1], worker)

    def test_regression_finish_reason_falls_back_to_top_level(self):
        """SHOULD_FIX [finish-reason-fallback]: a part without a reason
        inherits the top-level step_finish reason."""
        from omb_runner.adapters.opencode import OpencodeAdapter

        report = {"role": "code-reviewer", "verdict": "pass", "findings": [],
                  "checked_sha": "a", "evidence": ["ok"], "unverified_items": [], "next_action": None}
        req = CliRequest(run_id="r", step_name="verify", repo_root=".", executor="opencode",
                         model="opencode/test", effort="default", prompt="t", result_kind="verifier")
        stream = "\n".join(json.dumps(e) for e in (
            {"type": "step_start", "sessionID": "parent"},
            {"type": "text", "sessionID": "parent",
             "part": {"messageID": "m", "text": json.dumps(report)}},
            {"type": "step_finish", "sessionID": "parent", "reason": "stop", "part": {"messageID": "m"}},
        ))
        self.assertEqual(OpencodeAdapter().parse_output(req, stream, None)[1], report)

    def test_regression_worker_cumulative_limit_is_16mib(self):
        """SHOULD_FIX [worker-output-limit]: a completed response whose
        records are each under 1 MiB but total over 1 MiB is retained."""
        from omb_runner.adapters.opencode import OpencodeAdapter
        from omb_runner.opencode_stream import worker_output

        worker = {"status": "completed", "changed_files": [], "commit_sha": None,
                  "test_summary": "x" * 1100442, "remaining_issues": [], "question": None}
        full = json.dumps(worker)
        half = len(full) // 2
        start = {"type": "step_start", "sessionID": "parent"}
        events = [
            start,
            dict(start, type="text", part={"id": "p1", "messageID": "m", "text": full[:half]}),
            dict(start, type="text", part={"id": "p1", "messageID": "m", "text": full[half:]}),
            dict(start, type="step_finish", part={"messageID": "m", "reason": "stop"}),
        ]
        req = CliRequest(run_id="r", step_name="work", repo_root=".", executor="opencode",
                         model="opencode/test", effort="default", prompt="t")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            path.write_text("".join(json.dumps(e) + "\n" for e in events))
            self.assertGreater(path.stat().st_size, 1024 * 1024)
            _, output, failure = worker_output(path)
            self.assertIsNone(failure)
            self.assertEqual(OpencodeAdapter().parse_output(req, output, None)[1], worker)

    def test_regression_response_state_parity_across_parsers(self):
        """SHOULD_FIX [response-state-divergence]: background_wait and
        typeless responses survive the worker; a second textless
        step_finish discards in the envelope parser too."""
        from omb_runner.adapters.opencode import OpencodeAdapter
        from omb_runner.opencode_stream import worker_output

        report = {"role": "code-reviewer", "verdict": "pass", "findings": [],
                  "checked_sha": "a", "evidence": ["ok"], "unverified_items": [], "next_action": None}
        worker = {"status": "completed", "changed_files": [], "commit_sha": None,
                  "test_summary": "done", "remaining_issues": [], "question": None}
        start = {"type": "step_start", "sessionID": "parent"}
        req_w = CliRequest(run_id="r", step_name="work", repo_root=".", executor="opencode",
                           model="opencode/test", effort="default", prompt="t")
        req_v = CliRequest(run_id="r", step_name="verify", repo_root=".", executor="opencode",
                           model="opencode/test", effort="default", prompt="t", result_kind="verifier")
        finish = dict(start, type="step_finish", part={"messageID": "m", "reason": "stop"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            wait = dict(start, type="background_wait", jobs=[])
            txt = dict(start, type="text", part={"messageID": "m", "text": json.dumps(worker)})
            path.write_text("".join(json.dumps(e) + "\n" for e in (start, txt, wait, finish)))
            _, output, _ = worker_output(path)
            self.assertEqual(OpencodeAdapter().parse_output(req_w, output, None)[1], worker)
            typeless = {"sessionID": "parent", "part": {"messageID": "m", "text": json.dumps(worker)}}
            path.write_text("".join(json.dumps(e) + "\n" for e in (start, typeless, finish)))
            _, output, _ = worker_output(path)
            self.assertEqual(OpencodeAdapter().parse_output(req_w, output, None)[1], worker)
        vtext = dict(start, type="text", part={"messageID": "m", "text": json.dumps(report)})
        twice = "\n".join(json.dumps(e) for e in (start, vtext, finish, finish))
        self.assertIsNone(OpencodeAdapter().parse_output(req_v, twice, None)[1])

    def test_regression_overflow_handoff_keeps_superseded_keys(self):
        """SHOULD_FIX [overflow-state-handoff]: the overflow tail scan
        inherits superseded response keys, so a trailing superseded
        fragment whose finish arrives in the tail cannot erase the
        parent's 429; a child oversized record preserves the report."""
        from omb_runner.adapters.opencode import read_review_progress

        report = {"role": "code-reviewer", "verdict": "pass", "findings": [],
                  "checked_sha": "a", "evidence": ["ok"], "unverified_items": [], "next_action": None}
        start = {"type": "step_start", "sessionID": "parent"}
        retry = dict(start, type="retry", error={"message": "HTTP 429 quota"})
        frag_a = dict(start, type="text", part={"id": "pa", "messageID": "ma", "text": json.dumps(report)})
        frag_b = dict(start, type="text", part={"id": "pb", "messageID": "mb", "text": json.dumps(report)})
        filler = dict(start, type="thinking")
        finish_a = dict(start, type="step_finish", part={"messageID": "ma", "reason": "stop"})
        events = [start, retry, frag_a, frag_b]
        # Push past the record limit inside the main scan (ma superseded
        # by mb), then put the superseded fragment + its finish beyond
        # the handoff point, inside the overflow tail window.
        events += [filler] * 100002
        events += [frag_a, finish_a]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            path.write_text("".join(json.dumps(e) + "\n" for e in events))
            progress = read_review_progress(path, final=True)
            self.assertIn("429", progress.provider_error or "")
            # Child oversized record after a completed parent report.
            child_big = {"type": "text", "sessionID": "child",
                         "part": {"id": "px", "messageID": "mc", "text": "z" * 9000000}}
            finish_b = dict(start, type="step_finish", part={"messageID": "mb", "reason": "stop"})
            path.write_text("".join(json.dumps(e) + "\n" for e in (start, frag_b, finish_b, child_big)))
            progress = read_review_progress(path, final=True)
            self.assertEqual(progress.report, report)
            self.assertTrue(progress.report_is_current)

    def test_regression_malformed_type_is_not_a_parent_diagnostic(self):
        """SHOULD_FIX [malformed-type-diagnostic-classification]:
        array/number/empty-string types are broken kinds, not
        typeless diagnostics attributable to the parent."""
        from omb_runner.opencode_stream import is_diagnostic_event, worker_output

        for bad_type in ([], 123, ""):
            with self.subTest(bad_type=bad_type):
                self.assertFalse(is_diagnostic_event(
                    {"type": bad_type, "error": {"message": "HTTP 429"}}))
        self.assertTrue(is_diagnostic_event({"error": {"message": "HTTP 429"}}))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            bad = {"type": [], "error": {"message": "HTTP 429 quota"}}
            path.write_text(json.dumps(bad) + "\n")
            _, output, failure = worker_output(path, failed=True)
            self.assertEqual(output, "")
            self.assertNotIn("429", failure or "")

    def test_export_completed_jobs_terminates_group_on_base_exception(self):
        """Regression [export-process-group-cleanup]: interruption during the
        export wait terminates the process group and propagates."""
        from omb_runner.adapters.opencode import OpenCodeReviewProgress
        from omb_runner.cli_runner import _export_completed_jobs

        class FakeProc:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        progress = OpenCodeReviewProgress(session_id="parent")
        cmd = type("Cmd", (), {"cwd": "."})()
        config = RunnerConfig(state_dir=Path("."), opencode_bin="opencode")
        with patch("omb_runner.cli_runner.subprocess.Popen", return_value=FakeProc()), \
                patch("omb_runner.cli_runner._wait_with_memory_guard", side_effect=KeyboardInterrupt), \
                patch("omb_runner.cli_runner._terminate_process_group") as terminate:
            with self.assertRaises(KeyboardInterrupt):
                _export_completed_jobs(progress, config, cmd, {})
            terminate.assert_called_once()

    def test_parent_diagnostics_survive_new_steps_until_a_completed_retry(self):
        from omb_runner.adapters.opencode import read_review_progress
        from omb_runner.opencode_stream import worker_output

        start = {"type": "step_start", "sessionID": "parent"}
        retry = dict(start, type="retry", message="HTTP 429")
        error = dict(start, type="error", message="HTTP 401")
        text = dict(start, type="text", part={"messageID": "m", "text": "done"})
        end = dict(start, type="step_finish", part={"messageID": "m", "reason": "stop"})
        child = dict(error, sessionID="child")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "events"
            for events, marker in (
                ([start, retry, start], "429"),
                ([retry, start, child, start, end], "429"),
                ([start, retry, text, start, end], "429"),
                ([start, retry, child, start, text, end], None),
                ([start, error, start, text, end], "401"),
            ):
                path.write_text("".join(json.dumps(e) + "\n" for e in events))
                for resume in (None, "parent"):
                    with self.subTest(events=events, resume=resume):
                        failure = worker_output(path, resume)[2]
                        if marker:
                            self.assertIn(marker, failure or "")
                        else:
                            self.assertIsNone(failure)
                for limit in (1, 1024 * 1024):
                    with self.subTest(events=events, limit=limit), patch(
                            "omb_runner.adapters.opencode.EGM_LOG_LIMIT", limit):
                        failure = read_review_progress(path, final=True).provider_error
                        if marker:
                            self.assertIn(marker, failure or "")
                        else:
                            self.assertIsNone(failure)

    def test_review_and_worker_recover_framing_only_at_a_parent_step_boundary(self):
        from omb_runner.adapters.opencode import completed_review_jobs, read_review_progress
        from omb_runner.opencode_stream import worker_output
        report = {"verdict": "pass", "findings": []}
        events = [
            {"type": "step_start"},
            {"type": "text", "part": {"messageID": "m", "text": json.dumps(report)}},
            {"type": "step_finish", "part": {"messageID": "m", "reason": "stop"}},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            stream = "".join(json.dumps(dict(e, sessionID="parent")) + "\n" for e in events)
            path.write_text("Using configured provider\n" + stream)
            self.assertEqual(read_review_progress(path, final=True).report, report)
            path.write_text('{"type": broken\n' + stream)
            self.assertEqual(read_review_progress(path, final=True).report, report)
            self.assertIsNone(worker_output(path)[2])
            first, rest = stream.split("\n", 1)
            launched = json.dumps({"type": "tool_use", "sessionID": "parent",
                                   "part": {"tool": "subagent", "state": {"status": "completed",
                                            "input": {"description": "check"},
                                            "metadata": {"metadata": {"sessionID": "child"}}}}})
            path.write_text(first + '\n{"type": broken\n' + launched + "\n" + first + "\n" + rest)
            progress = read_review_progress(path, final=True)
            self.assertEqual(progress.report, report)
            self.assertEqual(progress.launched_jobs, {"child": "check"})
            self.assertEqual(completed_review_jobs(progress, {"info": {"id": "parent"}, "messages": []}), set())
            self.assertIsNone(worker_output(path)[2])
            path.write_text(first + '\n{"type": broken\n' + rest)
            self.assertIsNone(read_review_progress(path, final=True).report)
            self.assertIsNotNone(worker_output(path)[2])

    def test_long_log_preserves_final_report_and_wait(self):
        from omb_runner.adapters.opencode import read_review_progress
        report = {"verdict": "fail", "findings": ["Major regression"]}
        events = [{"type": "step_start"}] + [{"type": "tool_use", "part": {"tool": "read"}}] * 100
        events.extend([
            {"type": "text", "part": {"messageID": "m", "text": json.dumps(report)}},
            {"type": "step_finish", "part": {"messageID": "m", "reason": "stop"}},
            {"type": "background_wait", "jobs": [{"kind": "subagent", "id": "child", "title": "review"}]},
        ])
        with tempfile.TemporaryDirectory() as tmp, patch("omb_runner.adapters.opencode.EGM_EVENT_LIMIT", 512):
            path = Path(tmp) / "log"
            path.write_text("".join(json.dumps(dict(e, sessionID="parent")) + "\n" for e in events))
            progress = read_review_progress(path, final=True)
            self.assertEqual(progress.report, report)
            self.assertEqual(progress.waiting_jobs, {"child": "review"})
            events[-3]["part"]["text"] = "Review follows\n" + json.dumps(report) + "\nEnd"
            path.write_text("".join(json.dumps(dict(e, sessionID="parent")) + "\n" for e in events))
            self.assertEqual(read_review_progress(path, final=True).report, report)
            with patch("omb_runner.adapters.opencode.EGM_RECORD_LIMIT", len(events) - 1):
                self.assertIsNone(read_review_progress(path, final=True).report)
            with patch("omb_runner.adapters.opencode.EGM_LOG_LIMIT", path.stat().st_size - 1):
                self.assertIsNone(read_review_progress(path, final=True).report)

    def test_egm_completion_requires_matching_header_before_report(self):
        from omb_runner.adapters.opencode import OpenCodeReviewProgress, completed_review_jobs
        progress = OpenCodeReviewProgress(session_id="parent", report_message_id="m", launched_jobs={"child": "check"})
        notice = {"type": "synthetic", "metadata": {"source": "subagent", "childID": "child", "state": "completed"}}
        transcript = {"info": {"id": "parent"}, "messages": [notice, {"id": "m", "type": "assistant"}]}
        notice["text"] = '<background-result kind="subagent" sessionID="child" state="completed">Checked references.</background-result>'
        valid = notice["text"]
        progress.launched_jobs["child"] = 'Check "routing"'
        notice["text"] = valid.replace('>Checked', ' description="Check "routing"">Checked')
        self.assertEqual(completed_review_jobs(progress, transcript), {'Check "routing"'})
        progress.launched_jobs["child"] = "check"
        for body in ("", "  ", "Subagent completed without a text response."):
            notice["text"] = valid.replace('>Checked references.<', f' description="check">\n{body}\n<')
            self.assertFalse(completed_review_jobs(progress, transcript))
        notice["text"] = valid
        self.assertFalse(completed_review_jobs(progress, transcript))
        notice["text"] = valid.replace('>Checked', ' description="check">Checked')
        self.assertEqual(completed_review_jobs(progress, transcript), {"check"})
        transcript["messages"].append(dict(notice))
        self.assertEqual(completed_review_jobs(progress, transcript), {"check"})
        transcript["messages"].append({"id": "later", "type": "assistant"})
        self.assertFalse(completed_review_jobs(progress, transcript))
        transcript["messages"].pop()
        for child, state in (("other", "completed"), ("child", "running")):
            notice["text"] = f'<background-result kind="subagent" sessionID="{child}" state="{state}">state="completed"'
            self.assertFalse(completed_review_jobs(progress, transcript))

    def test_egm_deadline_requires_a_current_wait_and_bounds_grace(self):
        def event(kind, **data):
            return {"type": kind, "sessionID": "parent", **data}

        sha = "a" * 40
        report = {
            "role": "Codebase Details Goldfish", "verdict": "fail", "checked_sha": sha,
            "findings": ["[Major] `guide.md:1` disagrees with the implementation."],
            "evidence": ["Compared the documented behavior with the code."],
            "unverified_items": [], "next_action": None,
        }
        start = event("step_start")
        launch = event("tool_use", part={
            "tool": "subagent",
            "state": {"status": "completed", "input": {"description": "check docs"},
                      "metadata": {"metadata": {"sessionID": "child"}}},
        })
        wait = event("background_wait", jobs=[{"id": "child", "title": "check docs", "kind": "subagent"}])

        def reply(payload):
            return [
                event("text", part={"messageID": "m", "text": json.dumps(payload)}),
                event("step_finish", part={"messageID": "m", "reason": "stop"}),
            ]

        def run_case(root, events, required=(), *, stop=True, finder=False, finish_after_grace=False, early=False, midpoint=None, exit_code=0, startup_error=""):
            # The child emits a new wait event inside the grace period. It must
            # not reset the absolute deadline.
            later_events = [] if len(events) == 1 and "structured_output" in events[0] else [wait]
            if finish_after_grace:
                final = json.dumps(report)
                later_events = [
                    event("text", part={"messageID": "draft", "text": json.dumps({**report, "findings": []})}),
                    event("text", part={"messageID": "m", "text": final[:30]}),
                    event("text", part={"messageID": "m", "text": final[30:]}),
                    event("step_finish", part={"messageID": "m", "reason": "stop"}),
                ]
            followup = "".join(f"print({json.dumps(item)!r}, flush=True)\n" for item in later_events)
            transcript = {"info": {"id": "parent"}, "messages": [
                {"type": "synthetic", "metadata": {"source": "subagent", "childID": "child",
                                                   "state": "completed" if finish_after_grace else "error"},
                 "text": '<background-result kind="subagent" sessionID="child" state="completed" description="check docs">'
                         'Checked references.</background-result>'},
                {"id": "m", "type": "assistant"},
            ]}
            bin_path = _write_exec(root / "mock-opencode", (
                "import time, sys\n"
                f"if sys.argv[1] == 'session': print({json.dumps(transcript)!r}); sys.exit(0)\n"
                + "".join(f"print({json.dumps(item)!r}, flush=True)\n" for item in events)
                + f"print({startup_error!r}, file=sys.stderr)\n"
                + (f"sys.exit({exit_code})\n" if exit_code else "")
                + "time.sleep(2)\n" + followup + ("time.sleep(60)\n" if stop else "")
            ))
            cfg = RunnerConfig(state_dir=root / "state", opencode_bin=bin_path, block_on_critical_memory_pressure=False)
            req = CliRequest(
                run_id="egm-test", step_name="verify:code-reviewer:finder1" if finder else "verify:docs-auditor:egm:codebase-details",
                repo_root=str(root), executor="opencode", model="test/model", effort=None, prompt="verify",
                # Immediate failures test classification, not the 1.5 s deadline.
                # Give the mock interpreter time to start on a loaded host.
                read_only=True, result_kind="verifier", timeout_sec=6 if early or exit_code else 1.5,
                egm_checked_sha=None if finder else sha, egm_required_jobs=required, egm_observe_after_sec=midpoint,
            )
            with patch("omb_runner.cli_runner.EGM_BACKGROUND_GRACE_SEC", 1.5):
                result = run_cli(req, cfg)
            log = Path(result.stderr_log_path).read_text()
            return result, log

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "guide.md").write_text("Example\n")
            result, log = run_case(root, [start, launch, *reply(report), wait])
            self.assertEqual((result.status, result.error_detail), ("ok", EGM_DEADLINE_FAIL))
            self.assertEqual(result.structured_output["findings"], report["findings"])
            self.assertEqual(result.structured_output["unverified_items"], ["Optional subagent pending at report: check docs"])
            self.assertLess(log.index(EGM_DEADLINE_FAIL), log.index("egm_standalone_termination"))

            result, log = run_case(root, [start, launch, *reply(report), wait], early=True)
            self.assertEqual((result.status, result.error_detail), ("ok", EGM_REPORT_READY))
            self.assertEqual(result.structured_output["findings"], report["findings"])
            self.assertEqual(result.structured_output["unverified_items"], ["Optional subagent pending at report: check docs"])
            self.assertLess(log.index(EGM_REPORT_READY), log.index("egm_standalone_termination"))

            result, log = run_case(root, [start, launch, *reply(report), wait], early=True, midpoint=1)
            self.assertEqual(result.error_detail, EGM_DEADLINE_FAIL)
            self.assertEqual(result.structured_output["unverified_items"], ["Optional subagent pending at report: check docs"])
            self.assertEqual(log.count("egm_midpoint"), 1)
            self.assertNotIn(EGM_REPORT_READY, log)

            for events, required in (
                ([start, launch, wait, start], ("check docs",)),
                ([start, wait], ("check docs",)),
                ([start, launch, *reply({**report, "checked_sha": "b" * 40}), wait], ()),
                ([start, launch, *reply({**report, "verdict": "pass"}), wait], ()),
            ):
                with self.subTest(events=events):
                    result, log = run_case(root, events, required)
                    self.assertEqual((result.status, result.error_detail), ("timed_out", EGM_DEADLINE_UNVERIFIED))
                    self.assertNotIn("egm_grace_granted", log)

            fenced = reply(report)
            fenced[0]["part"]["text"] = "```json\n" + json.dumps(report) + "\n```"
            result, _ = run_case(root, [start, launch, *fenced, wait], ("check docs",))
            self.assertEqual(result.structured_output, report)

            result, log = run_case(root, [start, launch, *reply(report), wait], ("check docs",))
            self.assertEqual((result.status, result.error_detail), ("timed_out", EGM_DEADLINE_UNVERIFIED))
            self.assertEqual(result.structured_output, report)
            self.assertEqual(log.count("egm_grace_granted"), 1)

            result, log = run_case(root, [start, launch, wait], ("check docs",), stop=False, finish_after_grace=True)
            self.assertEqual(result.status, "ok")
            self.assertEqual(result.exit_code, 0)
            self.assertEqual(result.structured_output, report)
            self.assertEqual(log.count("egm_grace_granted"), 1)

            for error, status in (("429 Retry-After: 30", "quota_429"), ("authentication failed", "auth_error")):
                for events in ([], [start], [start, event("retry", message="retrying")]):
                    result, _ = run_case(root, events, ("check docs",), exit_code=1, startup_error=error)
                    self.assertEqual(result.status, status)
                    if status == "quota_429":
                        self.assertEqual(result.retry_after_sec, 30)
            result, _ = run_case(root, [start], ("check docs",), exit_code=0, early=True, stop=False,
                                 startup_error="429 Retry-After: 30")
            self.assertEqual((result.status, result.retry_after_sec), ("quota_429", 30))
            result, _ = run_case(root, [start, event("retry", message="429 Retry-After: 30")],
                                 ("check docs",), exit_code=1)
            self.assertEqual((result.status, result.retry_after_sec), ("quota_429", 30))
            result, _ = run_case(root, [start, *reply({"bad": True})], (), stop=False, early=True)
            self.assertEqual(result.status, "invalid_output")
            self.assertNotEqual(result.error_detail, "egm_required_jobs_unverified")
            result, _ = run_case(root, [start, *reply({"bad": True})], ("check docs",),
                                 stop=False, early=True, startup_error="429 Retry-After: 30")
            self.assertEqual(result.error_detail, "egm_required_jobs_unverified")
            result, _ = run_case(root, [{"structured_output": report}], (), stop=False, early=True)
            self.assertEqual(result.structured_output, report)
            result, _ = run_case(root, [{"structured_output": report}], ("check docs",), stop=False, early=True)
            self.assertEqual(result.status, "invalid_output")
            long_report = dict(report, evidence=["large evidence " * 5000])
            result, _ = run_case(root, [start, *reply(long_report)], stop=False, early=True)
            self.assertEqual(result.structured_output, long_report)
            quoted = dict(report, findings=["Unauthorized 429"])
            result, _ = run_case(root, [start, *reply(quoted)], ("check docs",), exit_code=1)
            self.assertEqual(result.status, "nonzero_exit")
            result, _ = run_case(root, [start, event("error", error="Unauthorized")],
                                 ("check docs",), exit_code=1)
            self.assertEqual(result.status, "auth_error")
            for message, expected, retry in (("429 Retry-After: 30", "quota_429", 30),
                                              ("unauthorized", "auth_error", None)):
                for prefix in ([], [start]):
                    diagnostic = event("error", error={"message": message})
                    if not prefix:
                        # Startup errors are process-level until the parent is established.
                        diagnostic.pop("sessionID", None)
                    result, _ = run_case(root, prefix + [diagnostic],
                                         ("check docs",), stop=False, early=True)
                    self.assertEqual((result.status, result.retry_after_sec), (expected, retry))

            with patch("omb_runner.adapters.opencode.EGM_EVENT_LIMIT", 8):
                result, _ = run_case(root, [start, event("text", part={"text": "429 rate limit"})],
                                     ("check docs",), stop=False, early=True)
                self.assertEqual(result.error_detail, "egm_required_jobs_unverified")
            with patch("omb_runner.cli_runner.EGM_EXPORT_LIMIT", 32):
                result, _ = run_case(root, [start, launch, wait], ("check docs",), stop=False, finish_after_grace=True)
                self.assertEqual(result.error_detail, "egm_required_jobs_unverified")

            for events in ([start, *reply(report)], [start, launch, *reply(report)],
                           [start, launch, *reply(report), wait, event("metadata")]):
                result, _ = run_case(root, events, ("check docs",), stop=False, early=True)
                self.assertEqual(result.error_detail, "egm_required_jobs_unverified")

            result, log = run_case(root, [start, launch, *reply(report), wait], finder=True)
            self.assertEqual(result.error_detail, "cli_timeout_expired")
            self.assertNotIn("egm_grace_granted", log)

    def test_codex_write_readonly_and_resume_argv_and_last_message_parsing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            argv_log = root / "codex_invocations.jsonl"
            mock_codex = _write_exec(
                root / "mock-codex",
                f"""
import json, sys
from pathlib import Path
args = sys.argv[1:]
_ = sys.stdin.read()
with open({str(argv_log)!r}, "a") as f:
    f.write(json.dumps({{"args": args, "cwd": str(Path.cwd())}}) + "\\n")
out_idx = args.index("-o") + 1
out_path = Path(args[out_idx])
out_path.write_text(json.dumps({{
    "status": "completed",
    "changed_files": ["a.py"],
    "commit_sha": None,
    "test_summary": "1 passed",
    "remaining_issues": [],
    "question": None,
}}))
print(json.dumps({{"type": "thread.started", "thread_id": "thr-codex-123"}}))
""",
            )
            cfg = RunnerConfig(state_dir=root / "state", db_path=root / "state" / "r.sqlite3", codex_bin=mock_codex)

            # 1. Write mode (no -C on resume, -C present on initial)
            r1 = run_cli(
                CliRequest(
                    run_id="r1", step_name="exec", repo_root=str(root),
                    executor="codex", model="gpt-6.1-sol", effort="high",
                    prompt="fix bug", read_only=False, attempt=1,
                ),
                cfg,
            )
            self.assertEqual(r1.status, "ok")
            self.assertEqual(r1.session_id, "thr-codex-123")
            self.assertEqual(r1.structured_output["changed_files"], ["a.py"])

            # 2. Read-only resume mode
            r2 = run_cli(
                CliRequest(
                    run_id="r1", step_name="verify", repo_root=str(root),
                    executor="codex", model="gpt-6.1-sol", effort="high",
                    prompt="verify", resume_session_id="thr-codex-123", read_only=True, attempt=2,
                ),
                cfg,
            )
            self.assertEqual(r2.status, "ok")

            calls = [json.loads(line) for line in argv_log.read_text().splitlines()]
            self.assertEqual(calls[0]["args"][:3], ["exec", "-C", str(root)])
            self.assertNotIn('sandbox_mode="read-only"', calls[0]["args"])
            self.assertEqual(calls[1]["args"][:3], ["exec", "resume", "thr-codex-123"])
            self.assertNotIn("-C", calls[1]["args"])
            self.assertIn('sandbox_mode="read-only"', calls[1]["args"])

            # 3. Read-only with OMB_CODEX_NO_SANDBOX=1 (container mode) omits sandbox_mode override
            with patch.dict(os.environ, {"OMB_CODEX_NO_SANDBOX": "1"}):
                r3 = run_cli(
                    CliRequest(
                        run_id="r1", step_name="verify", repo_root=str(root),
                        executor="codex", model="gpt-6.1-sol", effort="high",
                        prompt="verify", resume_session_id="thr-codex-123", read_only=True, attempt=3,
                    ),
                    cfg,
                )
            self.assertEqual(r3.status, "ok")
            calls = [json.loads(line) for line in argv_log.read_text().splitlines()]
            self.assertNotIn('sandbox_mode="read-only"', calls[2]["args"])

    def test_agy_modes_conversation_and_429_retry_parsing(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            argv_log = root / "agy_invocations.jsonl"
            mock_agy = _write_exec(
                root / "mock-agy",
                f"""
import json, os, sys
args = sys.argv[1:]
_ = sys.stdin.read()
with open({str(argv_log)!r}, "a") as f:
    f.write(json.dumps(args) + "\\n")
if "--conversation" not in args:
    sys.stderr.write("HTTP 429 rate limit exceeded. Retry-After: 420\\n")
    sys.exit(1)
print(json.dumps({{
    "conversation_id": "conv-agy-99",
    "structured_output": {{
        "status": "completed",
        "changed_files": ["b.py"],
        "commit_sha": None,
        "test_summary": "ok",
        "remaining_issues": [],
        "question": None,
    }},
}}))
""",
            )
            cfg = RunnerConfig(state_dir=root / "state", db_path=root / "state" / "r.sqlite3", agy_bin=mock_agy)

            res_429 = run_cli(
                CliRequest(
                    run_id="r2", step_name="exec", repo_root=str(root),
                    executor="agy", model="gemini-4-neon-high", effort="high",
                    prompt="edit", read_only=False, attempt=1,
                ),
                cfg,
            )
            self.assertEqual(res_429.status, "quota_429")
            self.assertEqual(res_429.retry_after_sec, 420)

            res_ro = run_cli(
                CliRequest(
                    run_id="r2", step_name="verify", repo_root=str(root),
                    executor="agy", model="gemini-4-neon-high", effort="high",
                    prompt="review", resume_session_id="conv-agy-99", read_only=True, attempt=2,
                ),
                cfg,
            )
            self.assertEqual(res_ro.status, "ok")
            self.assertEqual(res_ro.session_id, "conv-agy-99")

            calls = [json.loads(line) for line in argv_log.read_text().splitlines()]
            self.assertIn("accept-edits", calls[0])
            self.assertTrue(any(a.startswith("--print=edit") for a in calls[0]))
            self.assertIn("--disable-slash-commands", calls[0])
            self.assertIn("plan", calls[1])
            self.assertIn("--conversation", calls[1])
            self.assertTrue(any(a.startswith("--print=review") for a in calls[1]))
            self.assertNotIn("--disable-slash-commands", calls[1])
            self.assertTrue(calls[1][calls[1].index("--print-timeout") + 1].endswith("s"))

    def test_worker_session_and_error_are_bound_to_parent(self):
        from omb_runner.adapters.opencode import OpencodeAdapter
        from omb_runner.opencode_stream import worker_output
        result = {"status": "completed", "changed_files": [], "commit_sha": None,
                  "test_summary": "parent", "remaining_issues": [], "question": None}
        finish = {"type": "step_finish", "sessionID": "parent", "part": {"reason": "stop"}}
        events = [{"type": "step_start", "sessionID": "parent"},
                  {"type": "text", "sessionID": "parent", "part": {"text": "x" * 80000}},
                  {"type": "text", "sessionID": "parent", "part": {"text": json.dumps(result)}},
                  finish,
                  {"type": "error", "sessionID": "child", "message": "429"},
                  {"type": "text", "sessionID": "child", "part": {"text": json.dumps(dict(result, test_summary="child"))}}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "output"
            path.write_text("\n".join(json.dumps(event) for event in events))
            parent, output, error = worker_output(path)
            self.assertEqual((parent, error), ("parent", None))
            req = CliRequest(run_id="r", step_name="work", repo_root=directory, executor="opencode",
                             model="opencode/test", effort="default", prompt="test")
            self.assertEqual(OpencodeAdapter().parse_output(req, output, None), ("parent", result))
            from dataclasses import replace
            resumed = replace(req, resume_session_id="parent")
            direct = dict(result, status="needs_input", question="Continue?")
            self.assertEqual(OpencodeAdapter().parse_output(resumed, json.dumps(direct), None)[1], direct)
            envelope = json.dumps({"structured_output": result})
            self.assertEqual(OpencodeAdapter().parse_output(resumed, envelope, None)[1], result)
            events.insert(1, {"type": "retry", "sessionID": "parent", "message": "429"})
            path.write_text("\n".join(json.dumps(event) for event in events))
            self.assertEqual(OpencodeAdapter().parse_output(req, worker_output(path)[1], None)[1], result)
            prose = {"type": "text", "sessionID": "parent",
                     "part": {"text": "A literal { precedes the response. " + json.dumps(direct)}}
            # A standalone typed text event without step_finish is rejected
            # uniformly; prose extraction still works once the stream completes.
            self.assertIsNone(OpencodeAdapter().parse_output(resumed, json.dumps(prose), None)[1])
            prose_stream = "\n".join(json.dumps(e) for e in (events[0], prose, finish))
            self.assertEqual(OpencodeAdapter().parse_output(resumed, prose_stream, None)[1], direct)
            chunks = [json.dumps(direct), json.dumps(result)[:20], json.dumps(result)[20:]]
            messages = [dict(type="text", sessionID="parent", part=dict(messageID=str(int(i > 0)), text=t))
                        for i, t in enumerate(chunks)]
            # Direct adapter calls enforce step completion (review
            # [unfinished-worker-output]): a step_start stream needs a
            # matching step_finish to certify the assembled chunks.
            finish_m1 = dict(type="step_finish", sessionID="parent",
                             part=dict(messageID="1", reason="stop"))
            stream = "\n".join(json.dumps(event) for event in [events[0], *messages, finish_m1])
            self.assertEqual(OpencodeAdapter().parse_output(req, stream, None)[1], result)
            same_message = dict(type="text", sessionID="parent", part=dict(messageID="1", text=json.dumps(direct)))
            stream = "\n".join(json.dumps(event) for event in [events[0], *messages, same_message, finish_m1])
            self.assertEqual(OpencodeAdapter().parse_output(req, stream, None)[1], direct)
            for kind in ("step_start", "tool_use"):
                reset = json.dumps({"type": kind, "sessionID": "parent"})
                self.assertIsNone(OpencodeAdapter().parse_output(req, stream + "\n" + reset, None)[1])
            for suffix in ([], [dict(finish, part={"reason": "length"})]):
                path.write_text("\n".join(json.dumps(e) for e in [events[0], events[3], *suffix]))
                self.assertTrue(worker_output(path)[2])
            for terminal in ({"type": "error", "message": "429"}, {"error": "429"},
                             {"type": "error", "sessionID": "parent", "message": "x" * 1048576}):
                stream = [events[0], events[3], terminal]
                path.write_text("\n".join(json.dumps(event) for event in stream))
                parent, output, error = worker_output(path)
                self.assertEqual((parent, output), ("parent", ""))
                self.assertTrue(error)
            huge = {"sessionID": "child", "type": "text", "text": "x" * 1048576}
            path.write_text("\n".join(json.dumps(e) for e in (events[0], huge, events[0], events[3], finish)))
            parent, output, error = worker_output(path)
            self.assertIsNone(error)
            self.assertEqual(OpencodeAdapter().parse_output(req, output, None)[1], result)
            path.write_text("\n".join(json.dumps(e) for e in (events[0], huge, events[3], finish)))
            parent, output, error = worker_output(path)
            self.assertIsNone(error)
            self.assertEqual(OpencodeAdapter().parse_output(req, output, None)[1], result)
            with path.open("a") as log:
                log.write('\n{"sessionID":"parent","type":"error","message":')
            self.assertTrue(worker_output(path)[2])
            path.write_text(json.dumps(events[-1]))
            self.assertEqual(worker_output(path)[:2], (None, ""))
            big_chunk = {"type": "text", "sessionID": "parent", "part": {"text": " " * 550000}}
            path.write_text("\n".join(json.dumps(e) for e in (events[0], big_chunk, big_chunk, events[3], finish)))
            # Cumulative retained output is bounded at 16 MiB (the
            # stdout parse contract), not 1 MiB: two sub-1MiB records
            # totalling ~1.1MB are retained, not discarded for size.
            parent, output, _ = worker_output(path)
            self.assertEqual(parent, "parent")
            self.assertIn(" " * 550000, output)
            self.assertEqual(OpencodeAdapter().parse_output(req, output, None)[1], result)
            for envelope in ({"message": "429"}, {"error": {"message": "429"}}):
                path.write_text(json.dumps(envelope, indent=2))
                self.assertIn("429", worker_output(path, failed=True)[2])

    def test_chunked_text_without_step_finish_stays_incomplete(self):
        # Regression for the finish_m1 accommodation in
        # test_worker_session_and_error_are_bound_to_parent: direct
        # OpencodeAdapter calls require a matching step_finish (reason
        # "stop") to certify chunk-assembled output. The pre-existing
        # incomplete input -- the same chunks/same-message stream with
        # NO step_finish -- must stay rejected (not relaxed), while the
        # finished stream remains valid; a "length" finish also fails.
        from omb_runner.adapters.opencode import OpencodeAdapter
        result = {"status": "completed", "changed_files": [], "commit_sha": None,
                  "test_summary": "parent", "remaining_issues": [], "question": None}
        direct = dict(result, status="needs_input", question="Continue?")
        req = CliRequest(run_id="r", step_name="work", repo_root=".", executor="opencode",
                         model="opencode/test", effort="default", prompt="test")
        start = {"type": "step_start", "sessionID": "parent"}
        chunks = [json.dumps(direct), json.dumps(result)[:20], json.dumps(result)[20:]]
        messages = [dict(type="text", sessionID="parent",
                         part=dict(messageID=str(int(i > 0)), text=t))
                    for i, t in enumerate(chunks)]
        same_message = dict(type="text", sessionID="parent",
                            part=dict(messageID="1", text=json.dumps(direct)))
        finish_stop = dict(type="step_finish", sessionID="parent",
                           part=dict(messageID="1", reason="stop"))
        finish_length = dict(type="step_finish", sessionID="parent",
                             part=dict(messageID="1", reason="length"))

        def stream(*events):
            return "\n".join(json.dumps(event) for event in events)

        adapter = OpencodeAdapter()
        # Incomplete predecessor inputs: no step_finish -> rejected.
        self.assertIsNone(adapter.parse_output(req, stream(start, *messages), None)[1])
        self.assertIsNone(adapter.parse_output(req, stream(start, *messages, same_message), None)[1])
        # Valid finished inputs: matching step_finish certifies them.
        self.assertEqual(
            adapter.parse_output(req, stream(start, *messages, finish_stop), None)[1], result)
        self.assertEqual(
            adapter.parse_output(req, stream(start, *messages, same_message, finish_stop), None)[1],
            direct)
        # Non-stop finish does not certify completion.
        self.assertIsNone(adapter.parse_output(req, stream(start, *messages, finish_length), None)[1])

    def test_single_text_envelope_and_startup_diagnostics_are_not_completed(self):
        from omb_runner.adapters.opencode import read_review_progress
        from omb_runner.opencode_stream import worker_output

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "output"
            # A lone resumed-session text event has no step_finish: the
            # JSONL completion condition must reject it as incomplete.
            path.write_text(json.dumps({
                "type": "text", "sessionID": "parent",
                "part": {"messageID": "m", "text": '{"status": "completed"}'}}))
            parent, output, failure = worker_output(path, "parent")
            self.assertEqual((parent, output), ("parent", ""))
            self.assertTrue(failure)
            # Typeless single-object responses keep the legacy path.
            path.write_text(json.dumps({"sessionID": "parent", "part": {"text": "legacy"}}))
            self.assertEqual(worker_output(path, "parent")[1].strip(),
                             '{"sessionID": "parent", "part": {"text": "legacy"}}')
            # Session-less and session-carrying startup diagnostics are
            # both preserved, in arrival order, whichever comes first.
            events = [{"message": "first no-sid"},
                      {"type": "error", "sessionID": "ses", "error": {"message": "429 second"}}]
            for order in (events, list(reversed(events))):
                path.write_text("".join(json.dumps(e) + "\n" for e in order))
                failure = worker_output(path, failed=True)[2]
                self.assertIn("first no-sid", failure)
                self.assertIn("429 second", failure)
                self.assertLess(failure.index(order[0].get("message", "429 second")),
                                failure.index(order[1].get("message", "429 second")))
            # Review path: message-only diagnostics count only on failure.
            path.write_text("".join(json.dumps(e) + "\n" for e in [
                {"type": "step_start", "sessionID": "parent"}, {"message": "429 msgonly"}]))
            self.assertIn("429", read_review_progress(path, final=True, failed=True).provider_error)
            self.assertIsNone(read_review_progress(path, final=True).provider_error)

    def test_review_stream_blank_lines_and_single_envelope_classification(self):
        from omb_runner.adapters.opencode import read_review_progress
        from omb_runner.opencode_stream import classify_single_envelope, worker_output
        verdict = {"role": "code-reviewer", "verdict": "pass", "findings": [],
                   "checked_sha": "abc", "evidence": [], "unverified_items": [], "next_action": None}
        events = [{"type": "step_start", "sessionID": "parent"},
                  {"type": "text", "sessionID": "parent",
                   "part": {"messageID": "m", "id": "p1", "text": json.dumps(verdict)}},
                  {"type": "step_finish", "sessionID": "parent",
                   "part": {"messageID": "m", "reason": "stop"}}]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "output"
            # A blank line in a completed report stream is framing, not corruption.
            framed = [events[0], {}, events[1], {}, events[2]]
            lines = []
            for e in framed:
                lines.append(json.dumps(e) if e else "")
            path.write_text("\n".join(lines) + "\n")
            progress = read_review_progress(path, final=True)
            self.assertTrue(progress.report_is_current, progress)
            self.assertEqual(progress.report["verdict"], "pass")
            # A genuinely corrupted event still invalidates the stream.
            path.write_text("\n".join([json.dumps(events[0]), "{corrupted", json.dumps(events[1]),
                                          json.dumps(events[2])]) + "\n")
            self.assertIsNone(read_review_progress(path, final=True).report)
        # Single-envelope classification shares the JSONL rules.
        self.assertEqual(classify_single_envelope({"verdict": "pass", "error": None}), "legacy")
        self.assertEqual(classify_single_envelope({"type": "text", "text": "{}"}), "incomplete")
        self.assertEqual(classify_single_envelope({"error": {"message": "429"}}), "diagnostic")
        self.assertEqual(classify_single_envelope({"type": "error", "message": "429"}), "diagnostic")
        self.assertEqual(classify_single_envelope({"message": "x"}, failed=True), "diagnostic")
        self.assertEqual(classify_single_envelope({"message": "x"}), "legacy")
        # Symmetric worker rule: started-but-unfinished JSONL is a failure.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "output"
            path.write_text("\n".join(json.dumps(e) for e in [
                {"type": "step_start", "sessionID": "parent"},
                {"type": "tool_use", "sessionID": "parent", "part": {"messageID": "m"}}]))
            parent, output, failure = worker_output(path)
            self.assertEqual((parent, output), ("parent", ""))
            self.assertTrue(failure)

    def test_worker_single_envelope_typed_events_share_classifier_rules(self):
        from omb_runner.opencode_stream import worker_output
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "output"
            # Any lone stream-typed event without its step_finish is
            # incomplete, including events other than text/tool_use.
            for envelope in (
                {"type": "reasoning", "sessionID": "parent", "text": "thinking"},
                {"type": "patch", "sessionID": "parent", "part": {"text": "{}"}},
                {"type": "background_wait", "sessionID": "parent"},
                {"type": "synthetic", "sessionID": "parent", "text": "x"},
            ):
                path.write_text(json.dumps(envelope))
                parent, output, failure = worker_output(path, "parent")
                self.assertEqual((parent, output), ("parent", ""))
                self.assertTrue(failure, envelope)
            # A typed event carrying a non-diagnostic error field is not a
            # provider diagnostic: classify_single_envelope ignores `error`
            # whenever a stream type is present.
            path.write_text(json.dumps({
                "type": "reasoning", "sessionID": "parent", "error": "not diagnostic"}))
            parent, output, failure = worker_output(path)
            self.assertEqual((parent, output), (None, ""))
            self.assertEqual(failure, "OpenCode event without parent session")
            # Multi-line stream of non-text typed events without step_finish
            # must also be incomplete (matching single-envelope rules).
            path.write_text(
                json.dumps({"type": "reasoning", "sessionID": "parent", "text": "a"}) + "\n"
                + json.dumps({"type": "patch", "sessionID": "parent", "text": "b"}) + "\n"
            )
            parent, output, failure = worker_output(path, "parent")
            self.assertEqual((parent, output), ("parent", ""))
            self.assertTrue(failure)
            # Typeless single-object responses keep the legacy path.
            path.write_text(json.dumps({"sessionID": "parent", "part": {"text": "legacy"}}))
            parent, output, failure = worker_output(path, "parent")
            self.assertIsNone(failure)
            self.assertIn("legacy", output)

    def test_opencode_requires_provider_prefix_and_parses_session(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mock_opencode = _write_exec(
                root / "mock-opencode",
                """
import json, sys
print(json.dumps({
    "sessionID": "ses-oc-1",
    "part": {"text": json.dumps({
        "status": "needs_input",
        "changed_files": [],
        "commit_sha": None,
        "test_summary": "waiting",
        "remaining_issues": [],
        "question": "Which branch?",
    })},
}))
""",
            )
            cfg = RunnerConfig(state_dir=root / "state", db_path=root / "state" / "r.sqlite3", opencode_bin=mock_opencode)

            bad = run_cli(
                CliRequest(
                    run_id="r3", step_name="exec", repo_root=str(root),
                    executor="opencode", model="deepseek-v4.1-flash-free", effort="default",
                    prompt="go", attempt=1,
                ),
                cfg,
            )
            self.assertEqual(bad.status, "invalid_output")
            self.assertEqual(bad.error_detail, "opencode_model_missing_provider_prefix")

            ok = run_cli(
                CliRequest(
                    run_id="r3", step_name="exec", repo_root=str(root),
                    executor="opencode", model="opencode/deepseek-v4.1-flash-free", effort="default",
                    prompt="go", attempt=2,
                ),
                cfg,
            )
            self.assertEqual(ok.status, "needs_input")
            self.assertEqual(ok.session_id, "ses-oc-1")
            self.assertEqual(ok.structured_output["question"], "Which branch?")

            from omb_runner.adapters.opencode import OpencodeAdapter
            adapter = OpencodeAdapter()
            write_cmd = adapter.build_command(
                CliRequest(
                    run_id="r3", step_name="exec", repo_root=str(root),
                    executor="opencode", model="amazon-bedrock/global.amazon.ergo-1.0", effort="default",
                    prompt="go", read_only=False,
                ),
                cfg,
                str(root / "last.json"),
            )
            self.assertIn("--agent", write_cmd.argv)
            self.assertEqual(write_cmd.argv[write_cmd.argv.index("--agent") + 1], "build")
            ro_cmd = adapter.build_command(
                CliRequest(
                    run_id="r3", step_name="verify:code-reviewer", repo_root=str(root),
                    executor="opencode", model="amazon-bedrock/global.amazon.ergo-1.0", effort="default",
                    prompt="go", read_only=True,
                ),
                cfg,
                str(root / "last.json"),
            )
            self.assertEqual(ro_cmd.argv[ro_cmd.argv.index("--agent") + 1], "plan")

    def test_timeout_kills_entire_process_group(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child_pid_file = root / "child.pid"
            mock_codex = _write_exec(
                root / "mock-hang",
                f"""
import subprocess, sys, time
from pathlib import Path
child = subprocess.Popen([{sys.executable!r}, "-c", "import time; time.sleep(60)"])
Path({str(child_pid_file)!r}).write_text(str(child.pid))
time.sleep(60)
""",
            )
            cfg = RunnerConfig(state_dir=root / "state", db_path=root / "state" / "r.sqlite3", codex_bin=mock_codex)
            res = run_cli(
                CliRequest(
                    run_id="r-to", step_name="exec", repo_root=str(root),
                    executor="codex", model="gpt-6.1-sol", effort="high",
                    prompt="hang", timeout_sec=1, attempt=1,
                ),
                cfg,
            )
            self.assertEqual(res.status, "timed_out")
            self.assertTrue(child_pid_file.exists())
            child_pid = int(child_pid_file.read_text().strip())
            # Give kernel a brief moment to reap the terminated child.
            alive = True
            for _ in range(20):
                try:
                    os.kill(child_pid, 0)
                    time.sleep(0.05)
                except ProcessLookupError:
                    alive = False
                    break
            self.assertFalse(alive, f"child process {child_pid} survived killpg")

    def test_opencode_bare_step_finish_rejected_end_to_end(self):
        """Regression [opencode-step-protocol]: a bare step_finish must be
        rejected end-to-end for verifier streams (no legacy-finish synthesis)."""
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = {"role": "code-reviewer", "verdict": "pass", "findings": [], "checked_sha": "a" * 40,
                      "evidence": ["checked"], "unverified_items": [], "next_action": None}
            events = [
                {"type": "step_start", "sessionID": "s1"},
                {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": json.dumps(report)}},
                {"type": "step_finish", "sessionID": "s1"},
            ]
            stream = "\n".join(json.dumps(e) for e in events)
            binary = _write_exec(root / "mock-opencode", f"print({stream!r})\n")
            cfg = RunnerConfig(state_dir=root / "state", db_path=root / "r.sqlite3", opencode_bin=binary)
            result = run_cli(CliRequest(
                run_id="bare-finish", step_name="verify:code-reviewer:synth", repo_root=str(root),
                executor="opencode", model="opencode/test", effort="default",
                prompt="review", read_only=True, result_kind="verifier"), cfg)
            self.assertEqual(result.status, "invalid_output", result)
            self.assertIsNone(result.structured_output)

    def test_opencode_single_json_verifier_errors_preserve_retry_class(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for error, expected in (("429 Retry-After: 30", "quota_429"), ("unauthorized", "auth_error")):
                payload = json.dumps({"error": {"message": error}})
                binary = _write_exec(root / "mock-opencode", f"print({payload!r})\nraise SystemExit(1)")
                cfg = RunnerConfig(state_dir=root / "state", db_path=root / "r.sqlite3", opencode_bin=binary)
                result = run_cli(CliRequest(
                    run_id="error", step_name="verify:code-reviewer:synth", repo_root=str(root),
                    executor="opencode", model="opencode/deepseek-v4.1-flash-free", effort="default",
                    prompt="review", read_only=True, result_kind="verifier"), cfg)
                self.assertEqual(result.status, expected, result)
                self.assertIsNone(result.structured_output)

    def test_merge_verifier_uses_only_completed_final_parent_report(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = {"role": "code-reviewer", "verdict": "pass", "findings": [], "checked_sha": "a" * 40,
                      "evidence": ["checked"], "unverified_items": [], "next_action": None}
            def message(mid, text):
                return [{"type": "step_start", "sessionID": "parent"},
                        {"type": "text", "sessionID": "parent", "part": {"messageID": mid, "text": text}},
                        {"type": "step_finish", "sessionID": "parent", "part": {"messageID": mid, "reason": "stop"}}]
            from omb_runner.adapters.opencode import read_review_progress
            events = message("m1", json.dumps(report)) + [{"sessionID": "parent", "error": {"message": "429"}}]
            path = root / "events"
            path.write_text("\n".join(json.dumps(event) for event in events))
            progress = read_review_progress(path, final=True)
            self.assertFalse(progress.report_is_current)
            self.assertIn("429", progress.provider_error)
            for attempt, last in enumerate((json.dumps(report), "incomplete"), 1):
                events = message("m1", json.dumps(report)) + message("m2", last)
                stream = "\n".join(json.dumps(e) for e in events)
                binary = _write_exec(root / "mock-opencode", f"print({stream!r})")
                cfg = RunnerConfig(state_dir=root / "state", db_path=root / "r.sqlite3", opencode_bin=binary)
                result = run_cli(CliRequest(
                    run_id="final-report", step_name="verify:code-reviewer:synth", repo_root=str(root),
                    executor="opencode", model="opencode/deepseek-v4.1-flash-free", effort="default",
                    prompt="review", read_only=True, attempt=attempt, result_kind="verifier"), cfg)
                self.assertEqual(result.status == "ok", attempt == 1, result)
                self.assertEqual(result.structured_output, report if attempt == 1 else None)

    def test_opencode_ndjson_stream_concatenates_parts_and_extracts_prose_json(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            payload = json.dumps({
                "role": "code-reviewer",
                "verdict": "pass",
                "findings": [],
                "checked_sha": None,
                "evidence": ["checked"],
                "unverified_items": [],
                "next_action": None,
            })
            full_text = f"Here is the review:\n```json\n{payload}\n```\nDone."
            mid = len(full_text) // 2
            mock_opencode = _write_exec(
                root / "mock-opencode",
                f"""
import json
print(json.dumps({{"type": "step_start", "sessionID": "ses_real_1"}}))
print(json.dumps({{"type": "text", "sessionID": "ses_real_1", "part": {{"messageID": "msg_1", "text": {full_text[:mid]!r}}}}}))
print(json.dumps({{"type": "text", "sessionID": "ses_real_1", "part": {{"messageID": "msg_1", "text": {full_text[mid:]!r}}}}}))
print(json.dumps({{"type": "step_finish", "sessionID": "ses_real_1", "part": {{"messageID": "msg_1", "reason": "stop"}}}}))
""",
            )
            cfg = RunnerConfig(state_dir=root / "state", db_path=root / "state" / "r.sqlite3", opencode_bin=mock_opencode)
            res = run_cli(
                CliRequest(
                    run_id="r-oc-ndjson", step_name="verify:code-reviewer", repo_root=str(root),
                    executor="opencode", model="opencode/deepseek-v4.1-flash-free", effort="default",
                    prompt="review", read_only=True, attempt=1, result_kind="verifier",
                ),
                cfg,
            )
            self.assertEqual(res.status, "ok")
            self.assertEqual(res.session_id, "ses_real_1")
            self.assertEqual(res.structured_output["verdict"], "pass")

    def test_provider_retry_durations_are_whole_seconds_without_unit_prefix_truncation(self):
        from omb_runner.provider_diagnostics import provider_failure

        for value, expected in (
            ("250ms", 1), ("1001 milliseconds", 2), ("0.1s", 1), ("1.5 min", 90),
            ("30", 30), ("2m", 120), ("1 hour", 3600), ("9" * 4800, None),
            ("7malformed", None),
        ):
            with self.subTest(value=value[:20]):
                failure = provider_failure(f"429 Retry-After: {value}", now=1000)
                self.assertEqual(failure[0], "quota_429")
                self.assertEqual(failure[2], expected)
        self.assertIsNone(parse_retry_after_sec("reset_at: " + "8" * 30, now=1000))

    def test_codex_reset_date_parsing_and_exit0_ignores_mcp_stderr_auth_noise(self):
        expected_delta = int(datetime(2026, 11, 25, 13, 52).timestamp()) - 1795000000
        parsed = parse_retry_after_sec(
            "You've hit your usage limit. Try again at Nov 25th, 2026 1:52 PM.",
            now=1795000000,
        )
        self.assertIsInstance(parsed, int)
        self.assertGreater(parsed, 0)
        self.assertEqual(parsed, expected_delta)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mock_codex = _write_exec(
                root / "mock-codex",
                """
import json, sys
from pathlib import Path
args = sys.argv[1:]
_ = sys.stdin.read()
out_path = Path(args[args.index("-o") + 1])
out_path.write_text(json.dumps({
    "status": "completed",
    "changed_files": ["a.py"],
    "commit_sha": None,
    "test_summary": "ok",
    "remaining_issues": [],
    "question": None,
}), encoding="utf-8")
sys.stderr.write("rmcp::transport::worker AuthRequiredError unauthorized 401\\n")
print(json.dumps({"type": "thread.started", "thread_id": "thr-mcp-noise"}))
""",
            )
            cfg = RunnerConfig(state_dir=root / "state", db_path=root / "state" / "r.sqlite3", codex_bin=mock_codex)
            res = run_cli(
                CliRequest(
                    run_id="r-codex-noise", step_name="exec", repo_root=str(root),
                    executor="codex", model="gpt-6.1-sol", effort="high",
                    prompt="edit", attempt=1,
                ),
                cfg,
            )
            self.assertEqual(res.status, "ok")
            self.assertEqual(res.session_id, "thr-mcp-noise")

    def test_opencode_standalone_and_disables_configured_mcp_servers(self):
        from unittest.mock import patch
        from omb_runner.adapters.opencode import OpencodeAdapter

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            xdg = root / "xdg"
            (xdg / "opencode").mkdir(parents=True)
            (xdg / "opencode" / "opencode.json").write_text(
                json.dumps({
                    "mcp": {
                        "servers": {"github": {"type": "remote", "url": "https://example.test/mcp"}},
                        "aws-mcp": {"type": "local", "command": ["uvx", "mcp-proxy"]},
                    }
                }),
                encoding="utf-8",
            )
            repo = root / "repo"
            repo.mkdir()
            (repo / "opencode.json").write_text(
                json.dumps({"mcp": {"repo-tool": {"type": "local", "command": ["tool"]}}}),
                encoding="utf-8",
            )
            cfg = RunnerConfig(state_dir=root / "state", db_path=root / "state" / "r.sqlite3", opencode_bin="/fake/opencode")
            adapter = OpencodeAdapter()
            req = CliRequest(
                run_id="r-oc-mcp",
                step_name="exec",
                repo_root=str(repo),
                executor="opencode",
                model="amazon-bedrock/global.amazon.ergo-1.0",
                effort="default",
                prompt="hi",
            )
            base_env = {"XDG_CONFIG_HOME": str(xdg)}
            with patch.dict(os.environ, base_env, clear=False):
                os.environ.pop("OPENCODE_CONFIG", None)
                os.environ.pop("OPENCODE_CONFIG_CONTENT", None)
                os.environ.pop("OMB_OPENCODE_KEEP_MCP", None)
                cmd = adapter.build_command(req, cfg, str(root / "last.json"))
                self.assertIn("--standalone", cmd.argv)
                env_map = dict(cmd.env_overrides)
                self.assertIn("OPENCODE_CONFIG_CONTENT", env_map)
                override = json.loads(env_map["OPENCODE_CONFIG_CONTENT"])
                for name in ("aws-mcp", "github", "repo-tool"):
                    self.assertEqual(
                        override["mcp"][name],
                        {"type": "local", "command": ["true"], "enabled": False},
                    )

                # Preserves existing OPENCODE_CONFIG_CONTENT keys and explicit MCP overrides.
                os.environ["OPENCODE_CONFIG_CONTENT"] = json.dumps({
                    "model": "keep/me",
                    "mcp": {"github": {"type": "remote", "url": "https://keep.test"}},
                })
                merged_cmd = adapter.build_command(req, cfg, str(root / "last.json"))
                merged_override = json.loads(dict(merged_cmd.env_overrides)["OPENCODE_CONFIG_CONTENT"])
                self.assertEqual(merged_override["model"], "keep/me")
                self.assertEqual(merged_override["mcp"]["github"], {"type": "remote", "url": "https://keep.test"})
                self.assertFalse(merged_override["mcp"]["aws-mcp"]["enabled"])

                # Opt-out env disables automatic MCP suppression.
                os.environ["OMB_OPENCODE_KEEP_MCP"] = "1"
                keep_cmd = adapter.build_command(req, cfg, str(root / "last.json"))
                self.assertEqual(keep_cmd.env_overrides, ())

            # End-to-end: run_cli passes adapter env_overrides and lets req.env_overrides win.
            env_dump = root / "captured_env.json"
            mock_opencode = _write_exec(
                root / "mock-opencode-env",
                f"""
import json, os
from pathlib import Path
Path({str(env_dump)!r}).write_text(json.dumps({{
    "OPENCODE_CONFIG_CONTENT": os.environ.get("OPENCODE_CONFIG_CONTENT"),
    "CUSTOM_KEY": os.environ.get("CUSTOM_KEY"),
    "capture": os.environ.get("OMB_REVIEW_CAPTURE"),
    "shadow": os.environ.get("OMB_FINDER_SHADOW"),
}}), encoding="utf-8")
print(json.dumps({{"sessionID": "ses-env", "part": {{"text": json.dumps({{
    "status": "completed",
    "changed_files": [],
    "commit_sha": None,
    "test_summary": "ok",
    "remaining_issues": [],
    "question": None,
}})}}}}))
""",
            )
            cfg_exec = RunnerConfig(state_dir=root / "state", db_path=root / "state" / "r.sqlite3", opencode_bin=mock_opencode)
            with patch.dict(os.environ, base_env, OMB_FINDER_SHADOW="1", clear=False):
                os.environ.pop("OPENCODE_CONFIG", None)
                os.environ.pop("OPENCODE_CONFIG_CONTENT", None)
                os.environ.pop("OMB_OPENCODE_KEEP_MCP", None)
                res = run_cli(
                    CliRequest(
                        run_id="r-oc-env",
                        step_name="exec",
                        repo_root=str(repo),
                        executor="opencode",
                        model="amazon-bedrock/global.amazon.ergo-1.0",
                        effort="default",
                        prompt="hi",
                        env_overrides=(("CUSTOM_KEY", "from-req"), ("OMB_REVIEW_CAPTURE", "1")),
                    ),
                    cfg_exec,
                )
            self.assertEqual(res.status, "ok")
            captured = json.loads(env_dump.read_text(encoding="utf-8"))
            self.assertEqual(captured["CUSTOM_KEY"], "from-req")
            self.assertIsNone(captured["capture"])
            self.assertIsNone(captured["shadow"])
            self.assertIn("aws-mcp", json.loads(captured["OPENCODE_CONFIG_CONTENT"])["mcp"])

    def test_opencode_bedrock_expired_session_classified_as_auth_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mock_opencode = _write_exec(
                root / "mock-opencode-auth",
                """
import json, sys
print(json.dumps({"type": "step_start", "sessionID": "ses_expired"}))
print(json.dumps({
    "type": "error",
    "sessionID": "ses_expired",
    "error": {
        "type": "provider.auth",
        "message": "AWS default credential chain failed: Your session has expired. Please reauthenticate.",
    },
}))
sys.exit(1)
""",
            )
            cfg = RunnerConfig(state_dir=root / "state", db_path=root / "state" / "r.sqlite3", opencode_bin=mock_opencode)
            res = run_cli(
                CliRequest(
                    run_id="r-oc-auth",
                    step_name="exec",
                    repo_root=str(root),
                    executor="opencode",
                    model="amazon-bedrock/global.amazon.ergo-1.0",
                    effort="default",
                    prompt="hi",
                ),
                cfg,
            )
            self.assertEqual(res.status, "auth_error")
            self.assertEqual(res.error_detail, "authentication_error_detected")

    def test_linux_memory_pressure_level_thresholds_and_guards(self):
        from omb_runner.cli_runner import _linux_memory_pressure_level

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            meminfo = root / "meminfo"
            meminfo.write_text("MemTotal:       32768000 kB\nMemAvailable:   12000000 kB\n", encoding="utf-8")
            self.assertEqual(_linux_memory_pressure_level(3072, meminfo), 1)

            meminfo.write_text("MemTotal:       32768000 kB\nMemAvailable:    4096000 kB\n", encoding="utf-8")
            self.assertEqual(_linux_memory_pressure_level(3072, meminfo), 2)

            meminfo.write_text("MemTotal:       32768000 kB\nMemAvailable:    2048000 kB\n", encoding="utf-8")
            self.assertEqual(_linux_memory_pressure_level(3072, meminfo), 4)

            meminfo.write_text("MemTotal:       32768000 kB\n", encoding="utf-8")
            self.assertIsNone(_linux_memory_pressure_level(3072, meminfo))

            self.assertIsNone(_linux_memory_pressure_level(3072, root / "missing"))

            sym = root / "meminfo_link"
            sym.symlink_to(meminfo)
            self.assertIsNone(_linux_memory_pressure_level(3072, sym))

    def test_run_cli_defers_on_linux_critical_memory_pressure(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / "spawned.txt"
            mock_codex = _write_exec(
                root / "mock-codex",
                f"from pathlib import Path\nPath({str(marker)!r}).write_text('ran')\n",
            )
            cfg = RunnerConfig(
                state_dir=root / "state",
                db_path=root / "state" / "r.sqlite3",
                codex_bin=mock_codex,
                block_on_critical_memory_pressure=True,
                linux_critical_mem_available_mb=3072,
            )
            with patch("omb_runner.cli_runner._host_memory_pressure_level", return_value=4) as mock_pressure:
                res = run_cli(
                    CliRequest(
                        run_id="r-mem-linux",
                        step_name="exec",
                        repo_root=str(root),
                        executor="codex",
                        model="gpt-6.2-sol",
                        effort="high",
                        prompt="hi",
                    ),
                    cfg,
                )
            mock_pressure.assert_called_once_with(3072)
            self.assertEqual(res.status, "transient_error")
            self.assertEqual(res.error_detail, "host_memory_pressure_critical")
            self.assertEqual(res.retry_after_sec, 60)
            self.assertFalse(marker.exists())
            self.assertIn(
                "[omb-runner] deferring spawn: host memory pressure critical (level=4)",
                Path(res.stderr_log_path).read_text(encoding="utf-8"),
            )

    def test_cli_deadline_is_positive_and_independent_of_gate_timeout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            host = root / "host.env"
            host.write_text("OMB_RUNNER_CLI_TIMEOUT_SEC=1800\nOMB_RUNNER_GATE_TIMEOUT_SEC=1200\n")
            with patch.dict(os.environ, {"OMB_HOST_ENV_FILE": str(host)}, clear=True):
                cfg = RunnerConfig.from_env(state_dir=root)
                self.assertEqual((cfg.default_cli_timeout_sec, cfg.default_gate_timeout_sec), (1800, 1200))
                os.environ["OMB_RUNNER_CLI_TIMEOUT_SEC"] = "2400"
                self.assertEqual(RunnerConfig.from_env(state_dir=root).default_cli_timeout_sec, 2400)
                for invalid in ("0", "-1", "broken"):
                    os.environ["OMB_RUNNER_CLI_TIMEOUT_SEC"] = invalid
                    with self.subTest(value=invalid), self.assertRaises(ValueError):
                        RunnerConfig.from_env(state_dir=root)
                del os.environ["OMB_RUNNER_CLI_TIMEOUT_SEC"]
                os.environ["OMB_IGNORE_HOST_ENV"] = "1"
                self.assertEqual(RunnerConfig.from_env(state_dir=root).default_cli_timeout_sec, 900)

    def test_host_env_defaults_and_override_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            host_env = root / "host.env"
            host_env.write_text(
                "# 32GB VM profile\n"
                "export OMB_MAX_CONCURRENT_RUNS=3\n"
                "OMB_MAX_PARALLEL_VERIFIERS=4\n"
                "OMB_MAX_SUBPROCESS_RSS_MB='8192'\n"
                "OMB_SUBPROCESS_NICE=0\n"
                "OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB=4096\n",
                encoding="utf-8",
            )
            clean_keys = {
                "OMB_HOST_ENV_FILE": str(host_env),
                "OMB_IGNORE_HOST_ENV": "0",
            }
            with patch.dict(os.environ, clean_keys, clear=False):
                for key in (
                    "OMB_MAX_CONCURRENT_RUNS",
                    "OMB_MAX_PARALLEL_VERIFIERS",
                    "OMB_MAX_SUBPROCESS_RSS_MB",
                    "OMB_SUBPROCESS_NICE",
                    "OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB",
                ):
                    os.environ.pop(key, None)
                cfg = RunnerConfig.from_env(state_dir=root / "state")
                self.assertEqual(cfg.max_concurrent_runs, 3)
                self.assertEqual(cfg.max_parallel_verifiers, 4)
                self.assertEqual(cfg.max_subprocess_rss_mb, 8192)
                self.assertEqual(cfg.subprocess_nice, 0)
                self.assertEqual(cfg.linux_critical_mem_available_mb, 4096)

                # Explicit os.environ overrides host.env
                os.environ["OMB_MAX_PARALLEL_VERIFIERS"] = "2"
                cfg_override = RunnerConfig.from_env(state_dir=root / "state")
                self.assertEqual(cfg_override.max_parallel_verifiers, 2)
                self.assertEqual(cfg_override.max_concurrent_runs, 3)

            # Symlink host.env is rejected
            sym = root / "host_link.env"
            sym.symlink_to(host_env)
            with patch.dict(os.environ, {"OMB_HOST_ENV_FILE": str(sym), "OMB_IGNORE_HOST_ENV": "0"}, clear=False):
                with self.assertRaises(OSError):
                    RunnerConfig.from_env(state_dir=root / "state")

            # Missing host.env preserves 8GB macOS defaults
            with patch.dict(
                os.environ,
                {"OMB_HOST_ENV_FILE": str(root / "missing.env"), "OMB_IGNORE_HOST_ENV": "0"},
                clear=False,
            ):
                for key in (
                    "OMB_MAX_CONCURRENT_RUNS",
                    "OMB_MAX_PARALLEL_VERIFIERS",
                    "OMB_MAX_SUBPROCESS_RSS_MB",
                    "OMB_SUBPROCESS_NICE",
                    "OMB_LINUX_CRITICAL_MEM_AVAILABLE_MB",
                ):
                    os.environ.pop(key, None)
                cfg_default = RunnerConfig.from_env(state_dir=root / "state")
                self.assertEqual(cfg_default.max_concurrent_runs, 1)
                self.assertEqual(cfg_default.max_parallel_verifiers, 1)
                self.assertEqual(cfg_default.max_subprocess_rss_mb, 2560)
                self.assertEqual(cfg_default.subprocess_nice, 10)
                self.assertEqual(cfg_default.linux_critical_mem_available_mb, 3072)

    def test_host_env_allowlist_ignores_path_and_binary_keys(self):
        from omb_runner.config import HOST_ENV_KEYS, _load_host_env_defaults

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            host_env = root / "host.env"
            host_env.write_text(
                "OMB_MAX_CONCURRENT_RUNS=3\n"
                "OMB_RUNNER_STATE_DIR=/tmp/evil-state\n"
                "OMB_RUNNER_DB=/tmp/evil.db\n"
                "OMB_CODEX_BIN=/tmp/evil-codex\n"
                "OMB_PYTHON_BIN=/tmp/evil-python\n"
                "OMB_EGM_PLUGIN_ROOT=/tmp/evil-egm\n",
                encoding="utf-8",
            )
            with patch.dict(
                os.environ,
                {"OMB_HOST_ENV_FILE": str(host_env), "OMB_IGNORE_HOST_ENV": "0"},
                clear=False,
            ):
                for key in ("OMB_MAX_CONCURRENT_RUNS", "OMB_RUNNER_STATE_DIR", "OMB_RUNNER_DB",
                            "OMB_CODEX_BIN", "OMB_PYTHON_BIN", "OMB_EGM_PLUGIN_ROOT"):
                    os.environ.pop(key, None)
                loaded = _load_host_env_defaults()
                self.assertEqual(loaded, {"OMB_MAX_CONCURRENT_RUNS": "3"})
                self.assertTrue(set(loaded) <= HOST_ENV_KEYS)
                cfg = RunnerConfig.from_env(state_dir=root / "state")
                self.assertEqual(cfg.max_concurrent_runs, 3)
                self.assertEqual(cfg.state_dir, root / "state")
                self.assertNotEqual(cfg.codex_bin, "/tmp/evil-codex")
                self.assertNotEqual(cfg.python_bin, "/tmp/evil-python")
                self.assertNotEqual(str(cfg.egm_plugin_root), "/tmp/evil-egm")

    def test_host_env_read_is_bounded(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            host_env = root / "host.env"
            padding = "".join(f"# padding line {i}\n" for i in range(4000))
            self.assertGreater(len(padding), 65536)
            host_env.write_text(padding + "OMB_MAX_CONCURRENT_RUNS=9\n", encoding="utf-8")
            with patch.dict(
                os.environ,
                {"OMB_HOST_ENV_FILE": str(host_env), "OMB_IGNORE_HOST_ENV": "0"},
                clear=False,
            ):
                os.environ.pop("OMB_MAX_CONCURRENT_RUNS", None)
                cfg = RunnerConfig.from_env(state_dir=root / "state")
                self.assertEqual(cfg.max_concurrent_runs, 1)

    def test_host_env_boundary_straddle_never_parses_sliced_value(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            host_env = root / "host.env"
            # The setting starts at byte 65508, so the 64 KiB cap slices it to
            # "OMB_RUNNER_CLI_TIMEOUT_SEC=1"; that partial line must be dropped.
            host_env.write_bytes(b"#" * 65507 + b"\n" + b"OMB_RUNNER_CLI_TIMEOUT_SEC=1800\n")
            with patch.dict(
                os.environ,
                {"OMB_HOST_ENV_FILE": str(host_env), "OMB_IGNORE_HOST_ENV": "0"},
                clear=False,
            ):
                os.environ.pop("OMB_RUNNER_CLI_TIMEOUT_SEC", None)
                cfg = RunnerConfig.from_env(state_dir=root / "state")
                self.assertEqual(cfg.default_cli_timeout_sec, 900)

    def test_host_env_cap_counts_utf8_bytes_not_characters(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            host_env = root / "host.env"
            # 30k Korean characters are < 64 Ki characters but > 64 KiB bytes.
            padding = ("#" + "가" * 30000 + "\n").encode("utf-8")
            self.assertLess(len(padding.decode("utf-8")), 65536)
            self.assertGreater(len(padding), 65536)
            host_env.write_bytes(padding + b"OMB_RUNNER_CLI_TIMEOUT_SEC=1800\n")
            with patch.dict(
                os.environ,
                {"OMB_HOST_ENV_FILE": str(host_env), "OMB_IGNORE_HOST_ENV": "0"},
                clear=False,
            ):
                os.environ.pop("OMB_RUNNER_CLI_TIMEOUT_SEC", None)
                cfg = RunnerConfig.from_env(state_dir=root / "state")
                self.assertEqual(cfg.default_cli_timeout_sec, 900)

    def test_block_on_critical_memory_pressure_boolean_validation(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for raw, expected in (
                ("1", True), ("true", True), ("YES", True), ("on", True),
                ("0", False), ("false", False), ("No", False), ("off", False),
            ):
                with self.subTest(raw=raw), patch.dict(
                    os.environ,
                    {"OMB_BLOCK_ON_CRITICAL_MEMORY_PRESSURE": raw},
                    clear=False,
                ):
                    self.assertIs(
                        RunnerConfig.from_env(state_dir=root / "state").block_on_critical_memory_pressure,
                        expected,
                    )
            for raw in ("flase", "maybe", "2", "y"):
                with self.subTest(raw=raw), patch.dict(
                    os.environ,
                    {"OMB_BLOCK_ON_CRITICAL_MEMORY_PRESSURE": raw},
                    clear=False,
                ), self.assertRaises(ValueError):
                    RunnerConfig.from_env(state_dir=root / "state")
            host_env = root / "host.env"
            host_env.write_text("OMB_BLOCK_ON_CRITICAL_MEMORY_PRESSURE=flase\n", encoding="utf-8")
            with patch.dict(
                os.environ,
                {"OMB_HOST_ENV_FILE": str(host_env), "OMB_IGNORE_HOST_ENV": "0"},
                clear=False,
            ):
                os.environ.pop("OMB_BLOCK_ON_CRITICAL_MEMORY_PRESSURE", None)
                with self.assertRaises(ValueError):
                    RunnerConfig.from_env(state_dir=root / "state")

    def test_ignore_host_env_boolean_validation(self):
        # OMB_IGNORE_HOST_ENV must go through the same _bool_env policy as
        # every other boolean knob: misspellings raise ValueError instead of
        # silently evaluating to False and loading host.env.
        from omb_runner.config import _load_host_env_defaults

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            host_env = root / "host.env"
            host_env.write_text("OMB_MAX_CONCURRENT_RUNS=5\n", encoding="utf-8")
            for raw in ("1", "true", "YES", "on"):
                with self.subTest(raw=raw), patch.dict(
                    os.environ,
                    {"OMB_HOST_ENV_FILE": str(host_env), "OMB_IGNORE_HOST_ENV": raw},
                    clear=False,
                ):
                    os.environ.pop("OMB_MAX_CONCURRENT_RUNS", None)
                    self.assertEqual(_load_host_env_defaults(), {})
                    self.assertEqual(
                        RunnerConfig.from_env(state_dir=root / "state").max_concurrent_runs, 1
                    )
            for raw in ("0", "false", "No", "off"):
                with self.subTest(raw=raw), patch.dict(
                    os.environ,
                    {"OMB_HOST_ENV_FILE": str(host_env), "OMB_IGNORE_HOST_ENV": raw},
                    clear=False,
                ):
                    os.environ.pop("OMB_MAX_CONCURRENT_RUNS", None)
                    self.assertEqual(
                        _load_host_env_defaults(), {"OMB_MAX_CONCURRENT_RUNS": "5"}
                    )
            for raw in ("ture", "flase", "maybe", "2"):
                with self.subTest(raw=raw), patch.dict(
                    os.environ,
                    {"OMB_HOST_ENV_FILE": str(host_env), "OMB_IGNORE_HOST_ENV": raw},
                    clear=False,
                ), self.assertRaises(ValueError):
                    _load_host_env_defaults()
                with self.subTest(raw=raw), patch.dict(
                    os.environ,
                    {"OMB_HOST_ENV_FILE": str(host_env), "OMB_IGNORE_HOST_ENV": raw},
                    clear=False,
                ), self.assertRaises(ValueError):
                    RunnerConfig.from_env(state_dir=root / "state")

    def test_direct_config_construction_validates_timeouts_and_rss_cap(self):
        for kwargs in (
            {"default_cli_timeout_sec": 0},
            {"default_cli_timeout_sec": -1},
            {"default_cli_timeout_sec": True},
            {"default_gui_timeout_sec": 0},
            {"default_gate_timeout_sec": -5},
            {"max_subprocess_rss_mb": -1},
            {"max_subprocess_rss_mb": 1024 * 1024 + 1},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                RunnerConfig(**kwargs)
        cfg = RunnerConfig(default_cli_timeout_sec=1, default_gui_timeout_sec=1,
                           default_gate_timeout_sec=1, max_subprocess_rss_mb=1024 * 1024)
        self.assertEqual(cfg.max_subprocess_rss_mb, 1024 * 1024)

    def test_host_env_fifo_is_rejected_without_blocking(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fifo = root / "host.env"
            os.mkfifo(fifo)
            with patch.dict(
                os.environ,
                {"OMB_HOST_ENV_FILE": str(fifo), "OMB_IGNORE_HOST_ENV": "0"},
                clear=False,
            ):
                with self.assertRaises(OSError):
                    RunnerConfig.from_env(state_dir=root / "state")

    def test_linux_memory_pressure_fifo_returns_none_without_blocking(self):
        from omb_runner.cli_runner import _linux_memory_pressure_level

        with tempfile.TemporaryDirectory() as directory:
            fifo = Path(directory) / "meminfo"
            os.mkfifo(fifo)
            self.assertIsNone(_linux_memory_pressure_level(meminfo_path=fifo))

    def test_run_cli_terminates_process_group_on_wait_keyboard_interrupt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pid_file = root / "child.pid"
            bin_path = _write_exec(root / "mock-opencode", (
                "import os, time\n"
                f"path = {str(pid_file)!r}\n"
                "tmp = path + '.tmp'\n"
                "with open(tmp, 'w', encoding='utf-8') as fh:\n"
                "    fh.write(str(os.getpid()))\n"
                "os.replace(tmp, path)\n"
                "time.sleep(30)\n"
            ))
            cfg = RunnerConfig(state_dir=root / "state", opencode_bin=bin_path,
                               block_on_critical_memory_pressure=False)
            req = CliRequest(
                run_id="ki-test", step_name="exec", repo_root=str(root),
                executor="opencode", model="test/model", effort=None, prompt="hi",
                timeout_sec=30,
            )
            def interrupted_wait(*args, **kwargs):
                proc = args[0] if args else None
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    try:
                        if pid_file.is_file():
                            int(pid_file.read_text(encoding="utf-8").strip())
                            break
                    except (OSError, ValueError):
                        pass
                    if proc is not None and proc.poll() is not None:
                        raise AssertionError(f"child exited early ({proc.returncode}) before writing pid file")
                    time.sleep(0.02)
                else:
                    raise AssertionError("child did not write pid file before interrupt")
                raise KeyboardInterrupt

            with patch("omb_runner.cli_runner._wait_with_memory_guard",
                       side_effect=interrupted_wait):
                with self.assertRaises(KeyboardInterrupt):
                    run_cli(req, cfg)
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                try:
                    os.killpg(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.05)
            else:
                os.killpg(pid, 9)
                self.fail("spawned process group leaked after KeyboardInterrupt")
            with self.assertRaises(ProcessLookupError):
                os.killpg(pid, 0)

    def test_regression_child_error_envelope_not_in_plain_diagnostics(self):
        """BLOCKER [session-attribution]: foreign-session error envelopes
        must be dropped from plain diagnostics when parent is known."""
        from omb_runner.opencode_stream import diagnostic_tail, plain_diagnostics
        child = json.dumps({"sessionID": "child-1", "is_error": True, "result": "HTTP 429 Retry-After: 3600"})
        child2 = json.dumps({"sessionID": "child-2", "status": "error", "detail": "unauthorized"})
        parent = json.dumps({"sessionID": "parent", "is_error": True, "result": "HTTP 429 parent"})
        sessionless = json.dumps({"is_error": True, "result": "HTTP 429 unattributed"})
        text = "\n".join([child, child2, parent, sessionless, "HTTP 500 plain"])
        kept = plain_diagnostics(text, parent_session_id="parent")
        self.assertNotIn("child-1", kept)
        self.assertNotIn("child-2", kept)
        self.assertNotIn("unauthorized", kept)
        self.assertIn("parent", kept)
        self.assertIn("unattributed", kept)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            path.write_text(text + "\n")
            tail = diagnostic_tail(path, parent_session_id="parent")
            self.assertNotIn("child-1", tail)
            self.assertIn("unattributed", tail)

    def test_regression_truncated_json_extraction_fails_closed(self):
        """BLOCKER [truncated-json-extraction]: truncated structured JSON
        must not unwrap nested/stale objects; prose braces still skipped."""
        from omb_runner.opencode_stream import extract_single_json_object
        valid = {"role": "code-reviewer", "verdict": "pass", "findings": []}
        v = json.dumps(valid)
        for truncated in (
            '{"is_error": true, "result": ' + v + ', "tail": "trun',
            '{"draft": ' + v + ', "final": {"verdict": "fa',
            v + '\n{"role":"code-reviewer","verdict":"fail","findings":["issue',
            '[' + v + ', {"verdict": "fa',
        ):
            with self.subTest(truncated=truncated[:30]):
                self.assertIsNone(extract_single_json_object(truncated))
        self.assertEqual(extract_single_json_object("[code-reviewer] summary:\n" + v), valid)
        self.assertEqual(extract_single_json_object("Checked {foo}:\n" + v + "\n[done]"), valid)
        self.assertEqual(extract_single_json_object(v), valid)

    def test_regression_verifier_step_name_surrogate_and_non_ascii(self):
        """BLOCKER [surrogate-step-name]: lone-surrogate and non-ASCII
        verifier step names must not raise and must stay unique."""
        verdict = {"role": "code-reviewer", "verdict": "pass", "findings": [],
                   "checked_sha": "abc", "evidence": [], "unverified_items": [], "next_action": None}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mock = _write_exec(root / "mock-opencode",
                               "import json\nprint(json.dumps(" + repr(verdict) + "))\n")
            cfg = RunnerConfig(state_dir=root / "state", opencode_bin=mock,
                               block_on_critical_memory_pressure=False)
            names = []
            for step_name in ("verify:code-reviewer:\ud800", "verify:code-reviewer:caf\u00e9",
                              "verify:code-reviewer:cafe"):
                req = CliRequest(run_id="surr-" + str(len(names)), step_name=step_name, repo_root=str(root),
                                 executor="opencode", model="test/model", effort=None, prompt="hi",
                                 result_kind="verifier", read_only=True)
                res = run_cli(req, cfg)
                self.assertEqual(res.status, "ok", res)
                names.append(res.stdout_log_path)
            self.assertEqual(len(set(names)), 3)

    def test_regression_surrogate_parent_session_not_misclassified_as_child(self):
        """BLOCKER [surrogate-session-mismatch]: a corrupted parent line
        whose session id contains a lone surrogate (any session key)
        must invalidate worker/progress output, not be treated as child."""
        from omb_runner.adapters.opencode import read_review_progress
        from omb_runner.opencode_stream import worker_output
        verdict = {"verdict": "pass"}
        lone = "ses-\ud800"
        for key in ("sessionID", "sessionId", "thread_id"):
            with self.subTest(key=key), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "log"
                def ev(**kw):
                    return json.dumps({key: lone, **kw})
                bad = '{"' + key + '":"ses-\\ud800","type":"error","message":'
                path.write_text("\n".join([
                    ev(type="step_start"),
                    ev(type="text", part={"messageID": "m", "text": json.dumps(verdict)}),
                    ev(type="step_finish", part={"messageID": "m", "reason": "stop"}),
                    bad,
                ]) + "\n")
                self.assertIsNotNone(worker_output(path)[2])
                progress = read_review_progress(path, final=True)
                self.assertIsNone(progress.report)
                self.assertFalse(progress.report_is_current)

    def test_regression_parse_envelope_sessionless_and_trailing_resets(self):
        """SHOULD_FIX [parse-envelope-parity]: sessionless errors, trailing
        garbage/truncated/typeless lines reset; sanitized resume works."""
        from dataclasses import replace as _replace
        from omb_runner.adapters.opencode import OpencodeAdapter
        worker = {"status": "completed", "changed_files": [], "commit_sha": None,
                  "test_summary": "done", "remaining_issues": [], "question": None}
        req = CliRequest(run_id="r", step_name="work", repo_root=".", executor="opencode",
                         model="opencode/test", effort="default", prompt="t")
        adapter = OpencodeAdapter()
        start = json.dumps({"type": "step_start", "sessionID": "parent"})
        txt = json.dumps({"type": "text", "sessionID": "parent", "part": {"messageID": "m", "text": json.dumps(worker)}})
        fin = json.dumps({"type": "step_finish", "sessionID": "parent", "part": {"messageID": "m", "reason": "stop"}})
        base = "\n".join([start, txt, fin])
        self.assertEqual(adapter.parse_output(req, base, None)[1], worker)
        for trailing in (json.dumps({"is_error": True, "result": "aborted"}),
                         json.dumps({"type": "error", "message": "429"}),
                         "not-json-garbage", '{"type":"text"',
                         json.dumps({"foo": 1, "sessionID": "parent"})):
            with self.subTest(trailing=trailing[:30]):
                self.assertIsNone(adapter.parse_output(req, base + "\n" + trailing, None)[1])
        resumed = _replace(req, resume_session_id="ses-\ud800")
        lone_worker = dict(worker, test_summary="resumed")
        sid, result = adapter.parse_output(resumed, json.dumps(dict(lone_worker, sessionID="ses-\ud800")), None)
        self.assertEqual(sid, "ses-?")
        self.assertEqual(result["test_summary"], "resumed")

    def test_regression_worker_step_finish_and_trailing_garbage_parity(self):
        """SHOULD_FIX [worker-step-protocol-parity]: trailing garbage,
        non-stop finishes, textless stops, and post-stop same-mid text."""
        from omb_runner.adapters.opencode import OpencodeAdapter
        from omb_runner.opencode_stream import worker_output
        worker = {"status": "completed", "changed_files": [], "commit_sha": None,
                  "test_summary": "done", "remaining_issues": [], "question": None}
        req = CliRequest(run_id="r", step_name="work", repo_root=".", executor="opencode",
                         model="opencode/test", effort="default", prompt="t")
        start = {"type": "step_start", "sessionID": "parent"}
        txt = dict(start, type="text", part={"messageID": "m", "text": json.dumps(worker)})
        fin = dict(start, type="step_finish", part={"messageID": "m", "reason": "stop"})
        nonstop = dict(start, type="step_finish", part={"messageID": "m", "reason": "tool-calls"})
        second = dict(start, type="text", part={"messageID": "m", "text": json.dumps(dict(worker, test_summary="second"))})
        cases = {
            "trailing_garbage": ([start, txt, fin, "garbage"], True),
            "nonstop_then_stop": ([start, txt, nonstop, fin], True),
            "textless_stop": ([start, fin], True),
            "post_stop_same_mid_unfinished": ([start, txt, fin, second], True),
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            for name, (events, expect_failure) in cases.items():
                with self.subTest(case=name):
                    path.write_text("".join((e if isinstance(e, str) else json.dumps(e)) + "\n" for e in events))
                    parent, output, failure = worker_output(path)
                    self.assertEqual(parent, "parent")
                    self.assertIsNotNone(failure)
                    self.assertIsNone(OpencodeAdapter().parse_output(req, output, None)[1])
            # Post-stop same-mid text with its own stop replaces, not appends.
            path.write_text("".join(json.dumps(e) + "\n" for e in [start, txt, fin, second, fin]))
            _, output, failure = worker_output(path)
            self.assertIsNone(failure)
            self.assertEqual(OpencodeAdapter().parse_output(req, output, None)[1]["test_summary"], "second")
            # Banner garbage before any parent remains framing.
            path.write_text("Using configured provider\n" + "".join(json.dumps(e) + "\n" for e in [start, txt, fin]))
            self.assertIsNone(worker_output(path)[2])

    def test_regression_waiting_jobs_reset_on_non_json_trailing_line(self):
        """SHOULD_FIX [waiting-jobs-reset-regression]."""
        from omb_runner.adapters.opencode import read_review_progress
        start = {"type": "step_start", "sessionID": "parent"}
        wait = dict(start, type="background_wait",
                    jobs=[{"kind": "subagent", "id": "child", "title": "review"}])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            path.write_text(json.dumps(start) + "\n" + json.dumps(wait) + "\nnot-json-garbage\n")
            progress = read_review_progress(path, final=True)
            self.assertEqual(progress.waiting_jobs, {})
            self.assertFalse(progress.report_is_current)

    def test_regression_verifier_parse_output_shared_framing(self):
        """SHOULD_FIX [opencode-verifier-and-overflow-parity]: verifier
        parse_output tracks part.id, accepts _default/sessionId keys,
        and requires a matching stop under step protocol."""
        from omb_runner.adapters.opencode import OpencodeAdapter, read_review_progress
        valid = {"role": "code-reviewer", "verdict": "pass", "findings": [],
                 "checked_sha": "x", "evidence": [], "unverified_items": [], "next_action": None}
        fail = dict(valid, verdict="fail", findings=["stale"])
        req = CliRequest(run_id="r", step_name="verify", repo_root=".", executor="opencode",
                         model="opencode/test", effort="default", prompt="t", result_kind="verifier")
        adapter = OpencodeAdapter()
        def stream(events):
            return "\n".join(json.dumps(e) for e in events)
        # Distinct parts under one message must not concatenate.
        events = [
            {"type": "step_start", "sessionID": "parent"},
            {"type": "text", "sessionID": "parent", "part": {"messageID": "m", "id": "p1", "text": json.dumps(fail)}},
            {"type": "text", "sessionID": "parent", "part": {"messageID": "m", "id": "p2", "text": json.dumps(valid)}},
            {"type": "step_finish", "sessionID": "parent", "part": {"messageID": "m", "reason": "stop"}},
        ]
        self.assertEqual(adapter.parse_output(req, stream(events), None)[1], valid)
        # _default message id and alternate session key are honoured.
        events = [
            {"type": "step_start", "sessionId": "parent"},
            {"type": "text", "sessionId": "parent", "part": {"text": json.dumps(valid)}},
            {"type": "step_finish", "sessionId": "parent", "part": {"reason": "stop"}},
        ]
        self.assertEqual(adapter.parse_output(req, stream(events), None)[1], valid)
        # Step protocol without a stop finish certifies nothing.
        self.assertIsNone(adapter.parse_output(req, stream(events[:2]), None)[1])
        # Overflow recovery: retry must not clear across patch/non-stop finish.
        start = {"type": "step_start", "sessionID": "parent"}
        retry = dict(start, type="retry", message="HTTP 429")
        txt = dict(start, type="text", part={"messageID": "m", "text": json.dumps(valid)})
        fin = dict(start, type="step_finish", part={"messageID": "m", "reason": "stop"})
        nonstop = dict(start, type="step_finish", part={"messageID": "m", "reason": "tool-calls"})
        patch_event = dict(start, type="patch", part={"text": "x"})
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            for breaker in (patch_event, nonstop):
                with self.subTest(breaker=breaker["type"] + breaker.get("part", {}).get("reason", "")):
                    path.write_text("".join(json.dumps(e) + "\n" for e in [start, retry, txt, breaker, fin]))
                    with patch("omb_runner.adapters.opencode.EGM_LOG_LIMIT", 1):
                        progress = read_review_progress(path, final=True)
                    self.assertIn("429", progress.provider_error or "")


    def test_regression_structured_output_precedence_worker_and_verifier(self):
        """BLOCKER [structured-output-precedence]: structured_output/structuredOutput
        blocked/fail outranks plain text/result/data on both parser paths."""
        from omb_runner.adapters.opencode import OpencodeAdapter
        from dataclasses import replace
        worker_ok = {"status": "completed", "changed_files": [], "commit_sha": None,
                     "test_summary": "plain", "remaining_issues": [], "question": None}
        worker_blocked = dict(worker_ok, status="blocked", test_summary="structured")
        verdict_pass = {"role": "code-reviewer", "verdict": "pass", "findings": [],
                        "checked_sha": "a", "evidence": ["ok"], "unverified_items": [], "next_action": None}
        verdict_fail = dict(verdict_pass, verdict="fail", findings=["blocked"])
        adapter = OpencodeAdapter()
        worker_req = CliRequest(run_id="r", step_name="work", repo_root=".", executor="opencode",
                                model="opencode/test", effort="default", prompt="t")
        verifier_req = replace(worker_req, step_name="verify", result_kind="verifier")
        # Worker envelope with structured_output blocked + lower-priority text/result completed.
        for key in ("structured_output", "structuredOutput"):
            for other in ("text", "result", "data"):
                envelope = json.dumps({key: worker_blocked, other: worker_ok})
                with self.subTest(worker_key=key, other=other):
                    self.assertEqual(adapter.parse_output(worker_req, envelope, None)[1], worker_blocked)
                single = json.dumps({key: worker_blocked, "text": json.dumps(worker_ok)})
                self.assertEqual(adapter.parse_output(worker_req, single, None)[1], worker_blocked)
        # Verifier legacy envelope: structured_output fail outranks prose part.text pass.
        for key in ("structured_output", "structuredOutput", "data"):
            payload = {
                "sessionID": "s1", key: verdict_fail,
                "part": {"messageID": "m1", "text": json.dumps(verdict_pass)},
            }
            if key != "data":
                payload["text"] = json.dumps(verdict_pass)
            envelope = json.dumps(payload)
            with self.subTest(verifier_key=key):
                self.assertEqual(adapter.parse_output(verifier_req, envelope, None)[1], verdict_fail)

        # Error envelope in structured_output fails closed instead of falling through to text.
        from omb_runner.adapters.base import extract_expected_from_envelope
        err_worker = {"structured_output": {"is_error": True, "message": "failed"}, "text": json.dumps(worker_ok)}
        self.assertIsNone(extract_expected_from_envelope(err_worker, ("structured_output", "text"), "worker"))
        self.assertIsNone(adapter.parse_output(worker_req, json.dumps(err_worker), None)[1])
        err_verifier = {"structured_output": {"status": "error", "detail": "failed"}, "text": json.dumps(verdict_pass)}
        self.assertIsNone(extract_expected_from_envelope(err_verifier, ("structured_output", "text"), "verifier"))
        self.assertIsNone(adapter.parse_output(verifier_req, json.dumps(err_verifier), None)[1])

    def test_regression_unhashable_event_types_never_crash(self):
        """BLOCKER [unhashable-event-type]: non-string JSON type values fail
        closed across classifier, worker, progress, overflow, and envelope paths."""
        from unittest.mock import patch
        from omb_runner.adapters.opencode import OpencodeAdapter, read_review_progress
        from omb_runner.opencode_stream import classify_single_envelope, worker_output
        for value in ([], {}, ["text"]):
            self.assertEqual(classify_single_envelope({"type": value}), "incomplete")
        worker = {"status": "completed", "changed_files": [], "commit_sha": None,
                  "test_summary": "done", "remaining_issues": [], "question": None}
        req = CliRequest(run_id="r", step_name="work", repo_root=".", executor="opencode",
                         model="opencode/test", effort="default", prompt="t")
        adapter = OpencodeAdapter()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            for value in ([], {}, ["x"]):
                with self.subTest(event_type=value):
                    path.write_text(json.dumps({"type": value}))
                    parent, output, failure = worker_output(path)
                    self.assertTrue(failure)
                    self.assertIsNone(adapter.parse_output(req, output, None)[1])
                    events = [
                        {"type": "step_start", "sessionID": "parent"},
                        {"type": "text", "sessionID": "parent",
                         "part": {"messageID": "m", "text": json.dumps(worker)}},
                        {"type": "step_finish", "sessionID": "parent",
                         "part": {"messageID": "m", "reason": "stop"}},
                        {"type": value, "sessionID": "parent"},
                    ]
                    path.write_text("".join(json.dumps(e) + "\n" for e in events))
                    progress = read_review_progress(path, final=True)
                    self.assertFalse(progress.report_is_current)
                    self.assertIsNone(adapter.parse_output(req, path.read_text(), None)[1])
                    with patch("omb_runner.adapters.opencode.EGM_LOG_LIMIT", 1):
                        progress = read_review_progress(path, final=True)
                    self.assertEqual(progress.session_id, "parent")
                    self.assertFalse(progress.report_is_current)

    def test_regression_session_attribution_survives_invalid_and_overflow(self):
        """BLOCKER [session-attribution]: invalid/overflow snapshots keep the
        parent session so child error envelopes cannot trigger parent blocks."""
        from unittest.mock import patch
        from omb_runner.adapters.opencode import read_review_progress
        from omb_runner.cli_runner import run_cli
        from omb_runner.config import RunnerConfig
        start = json.dumps({"type": "step_start", "sessionID": "parent"})
        child_error = json.dumps({"sessionID": "child", "is_error": True,
                                  "result": "HTTP 429 Retry-After: 3600"})
        child_auth = json.dumps({"sessionID": "child2", "status": "error", "detail": "unauthorized"})
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "log"
            path.write_text(start + "\n" + child_error + "\n" + child_auth + '\n{"type":')
            progress = read_review_progress(path, final=True)
            self.assertEqual(progress.session_id, "parent")
            self.assertIsNone(progress.provider_error)
            with patch("omb_runner.adapters.opencode.EGM_LOG_LIMIT", 1):
                progress = read_review_progress(path, final=True)
            self.assertEqual(progress.session_id, "parent")
            self.assertIsNone(progress.provider_error)
            # E2E: verifier invalid stream after parent start must not classify
            # the child's error envelope as a parent quota/auth failure.
            stream = "\n".join([
                start, child_error, child_auth, '{"type": "text"',
            ]) + "\n"
            mock = _write_exec(root / "mock-opencode", f"print({stream!r})\n")
            cfg = RunnerConfig(state_dir=root / "state", opencode_bin=mock,
                               block_on_critical_memory_pressure=False)
            res = run_cli(CliRequest(
                run_id="r-attr", step_name="verify:code-reviewer:x", repo_root=str(root),
                executor="opencode", model="opencode/test", effort=None, prompt="verify",
                read_only=True, result_kind="verifier"), cfg)
            self.assertNotEqual(res.status, "quota_429")
            self.assertNotEqual(res.status, "auth_error")
            self.assertEqual(res.session_id, "parent")

    def test_regression_shared_json_extraction_fails_closed_everywhere(self):
        """BLOCKER [truncated-json-extraction]: shared scanner rejects truncated
        error envelopes, stale trailing objects, JSON arrays, and recursion."""
        from omb_runner.adapters.base import extract_last_expected_result
        from omb_runner.adapters.opencode import OpencodeAdapter
        from omb_runner.opencode_stream import extract_single_json_object
        worker = {"status": "completed", "changed_files": [], "commit_sha": None,
                  "test_summary": "done", "remaining_issues": [], "question": None}
        verdict = {"role": "code-reviewer", "verdict": "pass", "findings": [],
                   "checked_sha": "a", "evidence": ["ok"], "unverified_items": [], "next_action": None}
        for kind, result in (("worker", worker), ("verifier", verdict)):
            raw = json.dumps(result)
            for text in (
                '{"is_error": true, "result": ' + raw + ', "tail": "trun',
                raw + '\n{"role": "code-reviewer", "verdict": "fail", "findings": ["cut',
                '[' + raw + ']',
                '[' + raw + ', {"verdict": "fail',
            ):
                with self.subTest(kind=kind, text=text[:30]):
                    self.assertIsNone(extract_last_expected_result(text, kind))
            self.assertIsNone(extract_single_json_object('[' + raw + ']'))
            from unittest.mock import patch
            class _RecursingDecoder:
                def raw_decode(self, *_args, **_kwargs):
                    raise RecursionError("deep")
            with patch("omb_runner.envelope.json.JSONDecoder", _RecursingDecoder):
                self.assertIsNone(extract_last_expected_result('{"x": 1}', kind))
                self.assertIsNone(extract_single_json_object('{"x": 1}'))
            req = CliRequest(run_id="r", step_name="work", repo_root=".", executor="opencode",
                             model="opencode/test", effort="default", prompt="t", result_kind=kind)
            adapter = OpencodeAdapter()
            self.assertIsNone(adapter.parse_output(
                req, '{"is_error": true, "result": ' + raw + ', "tail": "trun', None)[1])
            self.assertIsNone(adapter.parse_output(req, '[' + raw + ']', None)[1])
            self.assertIsNone(adapter.parse_output(
                req, '{"text": ' + json.dumps(raw + '\n{"verdict": "cut'), None)[1])

    def test_regression_parse_envelope_stale_text_cannot_resurrect_result(self):
        """SHOULD_FIX [parse-envelope-stale-text]: assigning structured state
        clears stale text buffers/keys; a later finish for another message id
        must not discard a valid structured payload."""
        from omb_runner.adapters.opencode import OpencodeAdapter
        worker = {"status": "completed", "changed_files": [], "commit_sha": None,
                  "test_summary": "first", "remaining_issues": [], "question": None}
        second = dict(worker, status="blocked", test_summary="second")
        worker_req = CliRequest(run_id="r", step_name="work", repo_root=".", executor="opencode",
                                model="opencode/test", effort="default", prompt="t")
        verifier = {"role": "code-reviewer", "verdict": "fail", "findings": ["x"],
                    "checked_sha": "a", "evidence": ["ok"], "unverified_items": [], "next_action": None}
        verifier_req = CliRequest(run_id="r", step_name="verify", repo_root=".", executor="opencode",
                                  model="opencode/test", effort="default", prompt="t", result_kind="verifier")
        adapter = OpencodeAdapter()
        events = [
            {"type": "step_start", "sessionID": "s1"},
            {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "id": "p1", "text": json.dumps(worker)}},
            {"type": "text", "sessionID": "s1", "structured_output": second},
            {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "id": "p1", "text": "plain prose"}},
            {"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m1", "reason": "stop"}},
        ]
        self.assertIsNone(adapter.parse_output(worker_req, "\n".join(json.dumps(e) for e in events), None)[1])
        events = [
            {"type": "step_start", "sessionID": "s1"},
            {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": json.dumps(worker)}},
            {"type": "text", "sessionID": "s1", "structured_output": verifier},
            {"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m2", "reason": "stop"}},
        ]
        # Structured payloads stay bound to their own message: a
        # finish for m2 must not certify a structured_output carried
        # by m1 (or by no message at all).
        self.assertIsNone(adapter.parse_output(verifier_req, "\n".join(json.dumps(e) for e in events), None)[1])

    def test_regression_shared_verifier_framing_parity(self):
        """SHOULD_FIX [opencode-parser-duplication]: verifier uses shared framing:
        stale message entries clear, sessionless reset events apply, resume id
        is honored, arrays/truncation fail closed, response_message_id falls back."""
        from dataclasses import replace
        from omb_runner.adapters.opencode import OpencodeAdapter
        pass_obj = {"role": "code-reviewer", "verdict": "pass", "findings": [],
                    "checked_sha": "a", "evidence": ["ok"], "unverified_items": [], "next_action": None}
        base_req = CliRequest(run_id="r", step_name="verify", repo_root=".", executor="opencode",
                              model="opencode/test", effort="default", prompt="t", result_kind="verifier")
        adapter = OpencodeAdapter()
        def stream(events):
            return "\n".join(json.dumps(e) for e in events)
        start = {"type": "step_start", "sessionID": "s1"}
        text_pass = {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": json.dumps(pass_obj)}}
        finish = {"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m1", "reason": "stop"}}
        stale = [start, text_pass,
                 {"type": "text", "sessionID": "s1", "part": {"messageID": "m2", "text": "still working"}},
                 {"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m1", "reason": "stop"}}]
        self.assertIsNone(adapter.parse_output(base_req, stream(stale), None)[1])
        for trailing in ({"type": "turn.failed"}, {"error": {"message": "aborted"}}, {"is_error": True}):
            with self.subTest(sessionless_reset=trailing):
                self.assertIsNone(adapter.parse_output(base_req, stream([start, text_pass, finish, trailing]), None)[1])
        # req.resume_session_id is honored for sessionless events.
        resumed = replace(base_req, resume_session_id="parent")
        sessionless = [
            {"type": "text", "sessionID": "parent", "part": {"messageID": "m1", "text": json.dumps(pass_obj)}},
            {"type": "step_finish", "sessionID": "parent", "part": {"messageID": "m1", "reason": "stop"}},
        ]
        self.assertEqual(adapter.parse_output(resumed, stream(sessionless), None), ("parent", pass_obj))
        # Top-level/truncated arrays and deep recursion fail closed.
        self.assertIsNone(adapter.parse_output(base_req, json.dumps([pass_obj]), None)[1])
        self.assertIsNone(adapter.parse_output(base_req, "[" + json.dumps(pass_obj) + ', {"verdict": "fa', None)[1])
        # Empty part.messageID falls back to top-level messageID via shared helper.
        events = [
            start,
            {"type": "text", "sessionID": "s1", "messageID": "m1",
             "part": {"messageID": "", "text": json.dumps(pass_obj)}},
            {"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m1", "reason": "stop"}},
        ]
        self.assertEqual(adapter.parse_output(base_req, stream(events), None)[1], pass_obj)

    def test_regression_malformed_step_finish_clears_review_chunks(self):
        """SHOULD_FIX [read-review-progress-malformed-step-finish]: non-dict
        step_finish part clears buffered chunks before any later finish and
        never certifies via top-level reason."""
        from omb_runner.adapters.opencode import OpencodeAdapter, read_review_progress
        from omb_runner.opencode_stream import worker_output
        report = {"role": "code-reviewer", "verdict": "pass", "findings": [],
                  "checked_sha": "a", "evidence": ["ok"], "unverified_items": [], "next_action": None}
        start = {"type": "step_start", "sessionID": "s1"}
        text_ev = {"type": "text", "sessionID": "s1", "part": {"messageID": "m1", "text": json.dumps(report)}}
        good_finish = {"type": "step_finish", "sessionID": "s1", "part": {"messageID": "m1", "reason": "stop"}}
        req = CliRequest(run_id="r", step_name="verify", repo_root=".", executor="opencode",
                         model="opencode/test", effort="default", prompt="t", result_kind="verifier")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            for bad_finish in (
                {"type": "step_finish", "sessionID": "s1", "part": []},
                {"type": "step_finish", "sessionID": "s1", "messageID": "m1", "reason": "stop", "part": []},
            ):
                events = [start, text_ev, bad_finish, good_finish]
                raw = "".join(json.dumps(e) + "\n" for e in events)
                path.write_text(raw)
                progress = read_review_progress(path, final=True)
                self.assertIsNone(progress.report)
                self.assertFalse(progress.report_is_current)
                self.assertIsNotNone(worker_output(path)[2])
                self.assertIsNone(OpencodeAdapter().parse_output(req, raw, None)[1])

    def test_regression_overflow_progress_parity(self):
        """SHOULD_FIX [overflow-progress-parity]: prior non-retry diagnostics
        and retry_only state survive overflow; opening scan keeps no-newline
        lines and avoids duplicate startup errors; corrupt lines reset state."""
        from unittest.mock import patch
        from omb_runner.adapters.opencode import read_review_progress
        start = {"type": "step_start", "sessionID": "parent"}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"
            # (1) earlier non-retry parent error >256 KiB before the tail window.
            padding = {"type": "text", "sessionID": "parent",
                       "part": {"messageID": "p", "text": "x" * 120000}}
            events = [
                start,
                {"type": "error", "sessionID": "parent", "message": "HTTP 401 unauthorized"},
                padding, padding, padding,
                {"type": "text", "sessionID": "parent",
                 "part": {"messageID": "m", "text": json.dumps({"verdict": "pass"})}},
                {"type": "step_finish", "sessionID": "parent",
                 "part": {"messageID": "m", "reason": "stop"}},
            ]
            path.write_text("".join(json.dumps(e) + "\n" for e in events))
            with patch("omb_runner.adapters.opencode.EGM_RECORD_LIMIT", 4):
                progress = read_review_progress(path, final=True)
            self.assertEqual(progress.session_id, "parent")
            self.assertIn("401", progress.provider_error or "")
            self.assertIsNone(progress.report)
            # (2) opening scan processes unterminated final line and does not
            # duplicate a pre-start diagnostic when the file fits in one window.
            startup = {"type": "error", "sessionID": "parent", "message": "startup 429"}
            path.write_text(json.dumps(startup) + "\n" + json.dumps(start))
            with patch("omb_runner.adapters.opencode.EGM_LOG_LIMIT", 1):
                progress = read_review_progress(path, final=True)
            self.assertEqual(progress.session_id, "parent")
            self.assertEqual((progress.provider_error or "").count("startup 429"), 1)
            # (3) corrupt/non-JSON line resets response tracking so a later stop
            # cannot clear the preceding retry diagnostic.
            events = [
                start,
                {"type": "retry", "sessionID": "parent", "message": "HTTP 429 rate limit"},
                {"type": "text", "sessionID": "parent",
                 "part": {"messageID": "m", "text": "working"}},
                "not-json-garbage",
                {"type": "step_finish", "sessionID": "parent",
                 "part": {"messageID": "m", "reason": "stop"}},
            ]
            path.write_text("".join((e if isinstance(e, str) else json.dumps(e)) + "\n" for e in events))
            with patch("omb_runner.adapters.opencode.EGM_LOG_LIMIT", 1):
                progress = read_review_progress(path, final=True)
            self.assertEqual(progress.session_id, "parent")
            self.assertIn("429", progress.provider_error or "")
            # (4) Overflow after a completed step and a subsequent unrecovered
            # retry must not re-scan the earlier step_finish and erase the retry.
            events = [
                start,
                {"type": "text", "sessionID": "parent",
                 "part": {"messageID": "m1", "text": "first step"}},
                {"type": "step_finish", "sessionID": "parent",
                 "part": {"messageID": "m1", "reason": "stop"}},
                {"type": "retry", "sessionID": "parent", "message": "HTTP 429 after finish"},
                {"type": "text", "sessionID": "parent",
                 "part": {"messageID": "m2", "text": "still working"}},
            ]
            path.write_text("".join(json.dumps(e) + "\n" for e in events))
            with patch("omb_runner.adapters.opencode.EGM_RECORD_LIMIT", 4):
                progress = read_review_progress(path, final=True)
            self.assertEqual(progress.session_id, "parent")
            self.assertIn("HTTP 429 after finish", progress.provider_error or "")
    def test_regression_pr39_gate_findings(self):
        """BLOCKER/SHOULD_FIX [pr39-gate]: linear prose-aware JSON extraction,
        O(1) early-diagnostic buffering, string messageID validation,
        parentless step_finish rejection, sessionless resets in the worker,
        corrupt-line retry preservation, stringified structured errors,
        structured_output precedence in streaming/worker paths, stripped
        resume ids, and superseded-part protection in all three parsers."""
        from omb_runner.adapters.base import extract_expected_from_envelope, extract_last_expected_result
        from omb_runner.adapters.opencode import OpencodeAdapter, read_review_progress
        from omb_runner.envelope import extract_json_objects
        from omb_runner.opencode_stream import EarlyDiagnosticBuffer, worker_output

        verifier = {"role": "code-reviewer", "verdict": "pass", "findings": [],
                    "checked_sha": "a", "evidence": ["ok"], "unverified_items": [], "next_action": None}
        worker = {"status": "completed", "changed_files": [], "commit_sha": None,
                  "test_summary": "x", "remaining_issues": [], "question": None}
        start = {"type": "step_start", "sessionID": "parent"}

        def stream(events):
            return "".join((e if isinstance(e, str) else json.dumps(e)) + "\n" for e in events)

        verifier_req = CliRequest(run_id="r", step_name="v", repo_root=".", executor="opencode",
                                  model="opencode/test", effort="default", prompt="t", result_kind="verifier")
        worker_req = CliRequest(run_id="r", step_name="w", repo_root=".", executor="opencode",
                                model="opencode/test", effort="default", prompt="t")
        adapter = OpencodeAdapter()

        # Prose primitive brackets are skipped; object-bearing or truncated
        # (incl. primitive-led) arrays fail closed.
        for prose in ('arr[0]', 'footnote [1].', '[]', 'cfg["foo"]', '[note]'):
            self.assertEqual(extract_json_objects(prose + " " + json.dumps(verifier)), [verifier])
            self.assertEqual(extract_last_expected_result(prose + " " + json.dumps(worker), "worker"), worker)
        self.assertIsNone(extract_json_objects("[0, " + json.dumps(verifier) + ", "))
        self.assertIsNone(extract_json_objects("[true, " + json.dumps(verifier) + ", "))
        self.assertIsNone(extract_json_objects(json.dumps([verifier])))
        # Linear scan on prose-brace-heavy input (was quadratic).
        heavy = "{a} " * 50000 + json.dumps(verifier)
        began = time.monotonic()
        self.assertEqual(extract_json_objects(heavy), [verifier])
        self.assertLess(time.monotonic() - began, 2.0)

        # O(1) early-diagnostic buffer keeps only the newest entry over limit.
        buf = EarlyDiagnosticBuffer(100)
        for _ in range(5000):
            buf.append(None, "x" * 50, "error")
        self.assertLessEqual(len(buf.items), 2)
        self.assertLessEqual(buf.size, 100)

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"

            def check(events):
                path.write_text(stream(events))
                return path

            # Malformed (non-string) messageID fails closed: it must
            # not crash, fall back, or be certified by a missing id.
            bad_id = [start,
                      {"type": "text", "sessionID": "parent",
                       "part": {"messageID": ["m1"], "text": json.dumps(verifier)}},
                      {"type": "step_finish", "sessionID": "parent", "part": {"reason": "stop"}}]
            self.assertIsNone(adapter.parse_output(verifier_req, stream(bad_id), None)[1])
            self.assertIsNotNone(worker_output(check(bad_id))[2])

            # Orphan step_finish (no parent step_start) never certifies,
            # and a sessionless step_start does not leak a foreign session.
            orphan = [{"type": "text", "sessionID": "child",
                       "part": {"messageID": "m1", "text": json.dumps(verifier)}},
                      {"type": "step_finish", "sessionID": "child",
                       "part": {"messageID": "m1", "reason": "stop"}}]
            self.assertIsNone(adapter.parse_output(verifier_req, stream(orphan), None)[1])
            leaked = [{"type": "step_start"}] + orphan
            self.assertEqual(adapter.parse_output(verifier_req, stream(leaked), None), (None, None))

            # Sessionless reset after a finished parent step invalidates it.
            events = [start,
                      {"type": "text", "sessionID": "parent",
                       "part": {"messageID": "m1", "text": json.dumps(worker)}},
                      {"type": "step_finish", "sessionID": "parent",
                       "part": {"messageID": "m1", "reason": "stop"}},
                      {"type": "turn.failed"}]
            self.assertIsNotNone(worker_output(check(events))[2])

            # Corrupt parent line preserves the preceding 429 (worker + overflow).
            events = [start,
                      {"type": "retry", "sessionID": "parent", "message": "HTTP 429 rate limit"},
                      {"type": "text", "sessionID": "parent",
                       "part": {"messageID": "m1", "text": "working"}},
                      '{"type": broken',
                      {"type": "step_finish", "sessionID": "parent",
                       "part": {"messageID": "m1", "reason": "stop"}}]
            self.assertIn("429", worker_output(check(events))[2] or "")
            with patch("omb_runner.adapters.opencode.EGM_RECORD_LIMIT", 4):
                progress = read_review_progress(check(events), final=True)
            self.assertIn("429", progress.provider_error or "")

            # Many pre-parent retries stay fast (linear buffer tracking).
            retries = [{"type": "retry", "message": "HTTP 429 rate limit"}] * 8000 + [start]
            began = time.monotonic()
            progress = read_review_progress(check(retries), final=True)
            self.assertLess(time.monotonic() - began, 3.0)
            self.assertIn("429", progress.provider_error or "")

            # Stringified structured error envelopes fail closed everywhere.
            self.assertIsNone(extract_expected_from_envelope(
                {"structured_output": '{"is_error": true}', "text": json.dumps(worker)},
                ("structured_output", "text"), "worker"))
            events = [start,
                      {"type": "text", "sessionID": "parent",
                       "structured_output": '{"status": "error"}',
                       "part": {"messageID": "m1", "text": json.dumps(worker)}},
                      {"type": "step_finish", "sessionID": "parent",
                       "part": {"messageID": "m1", "reason": "stop"}}]
            self.assertIsNone(adapter.parse_output(worker_req, stream(events), None)[1])

            # Streaming verifier: structured_output outranks part.text, and
            # structured-only text events are honored.
            fail = dict(verifier, verdict="fail")
            events = [start,
                      {"type": "text", "sessionID": "parent", "structured_output": fail,
                       "part": {"messageID": "m1", "text": json.dumps(verifier)}},
                      {"type": "step_finish", "sessionID": "parent",
                       "part": {"messageID": "m1", "reason": "stop"}}]
            self.assertEqual(read_review_progress(check(events), final=True).report, fail)
            events = [start,
                      {"type": "text", "sessionID": "parent", "structured_output": verifier},
                      {"type": "step_finish", "sessionID": "parent", "part": {"reason": "stop"}}]
            self.assertEqual(read_review_progress(check(events), final=True).report, verifier)
            retained = worker_output(check(events))
            self.assertIsNone(retained[2])
            self.assertEqual(adapter.parse_output(verifier_req, retained[1], None)[1], verifier)

            # Resumed streams without step_start, with whitespace-padded id.
            events = [{"type": "text", "sessionID": "parent",
                       "part": {"messageID": "m1", "text": json.dumps(verifier)}},
                      {"type": "step_finish", "sessionID": "parent",
                       "part": {"messageID": "m1", "reason": "stop"}}]
            progress = read_review_progress(check(events), final=True, resume_session_id=" parent ")
            self.assertEqual((progress.session_id, progress.report), ("parent", verifier))
            self.assertEqual(worker_output(check(events), " parent ")[0], "parent")

            # Superseded-part trailing fragment ignored by every parser.
            second = dict(verifier, verdict="fail", findings=["m2"])
            events = [start,
                      {"type": "text", "sessionID": "parent",
                       "part": {"messageID": "m1", "text": json.dumps(verifier)}},
                      {"type": "text", "sessionID": "parent",
                       "part": {"messageID": "m2", "text": json.dumps(second)}},
                      {"type": "text", "sessionID": "parent",
                       "part": {"messageID": "m1", "text": "trailing fragment"}},
                      {"type": "step_finish", "sessionID": "parent",
                       "part": {"messageID": "m2", "reason": "stop"}}]
            self.assertEqual(adapter.parse_output(verifier_req, stream(events), None)[1], second)
            self.assertEqual(read_review_progress(check(events), final=True).report, second)
            retained = worker_output(check(events))
            self.assertIsNone(retained[2])
            self.assertEqual(adapter.parse_output(verifier_req, retained[1], None)[1], second)

    def test_regression_message_id_distinction_and_structured_binding(self):
        """BLOCKER [opencode-message-id-conflation / structured-output-
        message-id-bypass / truncated-json-array / review-progress-
        malformed-type / structured-output-policy / resumed-verifier]:
        distinct, missing, malformed and literal ``_default`` message
        ids never certify each other in any parser; structured
        payloads stay bound to their carrying message; truncated
        nested arrays fail closed in linear time; malformed event
        types and metadata dicts cannot hijack or clear retries."""
        from omb_runner.adapters.base import extract_expected_from_envelope
        from omb_runner.adapters.opencode import OpencodeAdapter, completed_review_jobs, read_review_progress
        from omb_runner.envelope import extract_json_objects, stringified_error_envelope
        from omb_runner.opencode_stream import response_message_id, worker_output

        verifier = {"role": "code-reviewer", "verdict": "pass", "findings": [],
                    "checked_sha": "a", "evidence": [], "unverified_items": [], "next_action": None}
        worker = {"status": "completed", "changed_files": [], "commit_sha": None,
                  "test_summary": "x", "remaining_issues": [], "question": None}
        start = {"type": "step_start", "sessionID": "parent"}
        adapter = OpencodeAdapter()
        vreq = CliRequest(run_id="r", step_name="v", repo_root=".", executor="opencode",
                          model="opencode/test", effort="default", prompt="t", result_kind="verifier")
        wreq = CliRequest(run_id="r", step_name="w", repo_root=".", executor="opencode",
                          model="opencode/test", effort="default", prompt="t")

        def stream(events):
            return "".join(json.dumps(e) + "\n" for e in events)

        def finish(mid=None):
            part = {"reason": "stop"}
            if mid is not None:
                part["messageID"] = mid
            return {"type": "step_finish", "sessionID": "parent", "part": part}

        def text(mid, payload):
            part = {"text": payload}
            if mid is not None:
                part["messageID"] = mid
            return {"type": "text", "sessionID": "parent", "part": part}

        # Tracking keys distinguish every category.
        self.assertNotEqual(response_message_id({}, {}), response_message_id({"messageID": "_default"}, {}))
        self.assertEqual(response_message_id({}, {}), response_message_id({}, {}))
        self.assertNotEqual(response_message_id({"messageID": ["m1"]}, {}), response_message_id({"messageID": ["m2"]}, {}))
        self.assertNotEqual(response_message_id({"messageID": 1}, {}), response_message_id({"messageID": 2}, {}))
        self.assertNotEqual(response_message_id({"messageID": "m1"}, {"messageID": ["bad"]}),
                            response_message_id({"messageID": "m1"}, {}))

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "log"

            def progress(events, **kw):
                path.write_text(stream(events))
                return read_review_progress(path, final=True, **kw)

            # Literal "_default" and missing ids certify neither way.
            for events in (
                [start, text("_default", json.dumps(verifier)), finish()],
                [start, text(None, json.dumps(verifier)), finish("_default")],
                [start, text(["m1"], json.dumps(verifier)), finish(["m2"])],
                [start, text(1, json.dumps(verifier)), finish(2)],
                [start, text(["m1"], json.dumps(verifier)), finish(["m1"])],
            ):
                with self.subTest(events=events):
                    self.assertIsNone(adapter.parse_output(vreq, stream(events), None)[1])
                    self.assertFalse(progress(events).report_is_current)
                    path.write_text(stream(events))
                    self.assertIsNotNone(worker_output(path)[2])

            # Structured payloads are bound to their carrying message.
            for events in (
                [start, {"type": "text", "sessionID": "parent", "structured_output": verifier,
                         "part": {"messageID": "m1"}}, finish("m2")],
                [start, {"type": "text", "sessionID": "parent", "structured_output": verifier}, finish("m2")],
            ):
                with self.subTest(events=events):
                    self.assertIsNone(adapter.parse_output(vreq, stream(events), None)[1])
                    self.assertFalse(progress(events).report_is_current)
            ok = [start, {"type": "text", "sessionID": "parent", "structured_output": verifier}, finish()]
            self.assertEqual(adapter.parse_output(vreq, stream(ok), None)[1], verifier)
            prog = progress(ok)
            self.assertTrue(prog.report_is_current)
            # Missing id is never reported as the synthetic "_default".
            self.assertIsNone(prog.report_message_id)
            transcript = {"info": {"id": "parent"},
                          "messages": [{"info": {"id": "_default", "role": "assistant"}}]}
            self.assertEqual(completed_review_jobs(prog, transcript), set())

            # Malformed event types fail closed everywhere.
            bad_type = [start, {"type": [], "sessionID": "parent", "structured_output": verifier}, finish()]
            self.assertFalse(progress(bad_type).report_is_current)
            self.assertIsNone(adapter.parse_output(vreq, stream(bad_type), None)[1])
            retry = {"type": "retry", "sessionID": "parent", "message": "HTTP 429"}
            bad_data = [start, retry, {"type": [], "sessionID": "parent", "data": {"tokens": 42}}, finish()]
            self.assertIn("429", progress(bad_data).provider_error or "")

            # Metadata dicts must not hijack legitimate part text.
            meta = [start, {"type": "text", "sessionID": "parent", "data": {"tokens": 42},
                            "part": {"messageID": "m1", "text": json.dumps(verifier)}}, finish("m1")]
            self.assertEqual(progress(meta).report, verifier)
            self.assertEqual(adapter.parse_output(vreq, stream(meta), None)[1], verifier)

            # part.structured_output is honoured (and its errors fail
            # closed) by the envelope parser, not only the retainers.
            part_struct = [start, {"type": "text", "sessionID": "parent",
                                   "part": {"messageID": "m1", "structured_output": verifier}}, finish("m1")]
            self.assertEqual(adapter.parse_output(vreq, stream(part_struct), None)[1], verifier)
            self.assertEqual(progress(part_struct).report, verifier)
            part_err = [start, {"type": "text", "sessionID": "parent",
                                "part": {"messageID": "m1", "structured_output": {"is_error": True},
                                         "text": json.dumps(verifier)}}, finish("m1")]
            self.assertIsNone(adapter.parse_output(vreq, stream(part_err), None)[1])

            # Worker: structured errors/empties never clear a retry;
            # a valid structured payload (even with empty part text)
            # does, on a matching finish.
            # Structured error blocks even present part text; empty
            # structured values with no part text are not content.
            events = [start, retry, {"type": "text", "sessionID": "parent",
                                     "structured_output": {"is_error": True},
                                     "part": {"messageID": "m1", "text": "ignored"}}, finish("m1")]
            path.write_text(stream(events))
            self.assertIsNotNone(worker_output(path)[2])
            for payload in (None, "", []):
                events = [start, retry, {"type": "text", "sessionID": "parent",
                                         "structured_output": payload,
                                         "part": {"messageID": "m1"}}, finish("m1")]
                path.write_text(stream(events))
                with self.subTest(structured=payload):
                    self.assertIsNotNone(worker_output(path)[2])
            events = [start, retry, {"type": "text", "sessionID": "parent", "structured_output": worker,
                                     "part": {"messageID": "m1", "text": ""}}, finish("m1")]
            path.write_text(stream(events))
            self.assertIsNone(worker_output(path)[2])

            # A superseded fragment cannot overwrite structured output.
            events = [start,
                      {"type": "text", "sessionID": "parent",
                       "part": {"messageID": "m1", "id": "p1", "text": json.dumps(worker)}},
                      {"type": "text", "sessionID": "parent", "structured_output": worker},
                      {"type": "text", "sessionID": "parent",
                       "part": {"messageID": "m1", "id": "p1", "text": "plain prose"}},
                      finish()]
            self.assertEqual(adapter.parse_output(wreq, stream(events), None)[1], worker)

        # Truncated object-bearing arrays fail closed (nesting/string
        # aware), while complete primitive bracket prose is skipped.
        vj = json.dumps(verifier)
        for txt in ('[[], ' + vj, '[0, [1], ' + vj + ', "cut', '["a]b", ' + vj + ', "cut'):
            with self.subTest(txt=txt[:24]):
                self.assertIsNone(extract_json_objects(txt))
        self.assertEqual(extract_json_objects('arr[0] footnote [1] [] ' + vj), [verifier])
        heavy = ('[0, ' + '1,' * 200 + '[""], ') * 100 + 'x'
        began = time.monotonic()
        self.assertIsNone(extract_json_objects(heavy))
        self.assertLess(time.monotonic() - began, 2.0)

        # Truncated stringified structured errors fail closed instead
        # of falling through to lower-priority text.
        self.assertTrue(stringified_error_envelope('{"is_error": true, "message": "cut'))
        self.assertIsNone(extract_expected_from_envelope(
            {"structured_output": '{"is_error": true, "message": "cut', "text": json.dumps(worker)},
            ("structured_output", "text"), "worker"))


class OpenCodeGateRegressionTests(IsolatedRunnerTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = self.root / "stdout"
        self.start = {"type": "step_start", "sessionID": "parent"}
        self.report = {"role": "code-reviewer", "verdict": "pass", "findings": [],
                       "checked_sha": "a", "evidence": ["ok"], "unverified_items": [], "next_action": None}
        self.worker = {"status": "completed", "changed_files": [], "commit_sha": None,
                       "test_summary": "done", "remaining_issues": [], "question": None}

    def _request(self, result_kind="verifier", **kwargs):
        return CliRequest(run_id="gate", step_name="verify", repo_root=str(self.root),
                          executor="opencode", model="opencode/test", effort="default",
                          prompt="verify", result_kind=result_kind, **kwargs)

    def _finish(self, mid="m"):
        return dict(self.start, type="step_finish", part={"messageID": mid, "reason": "stop"})

    def _events(self, *events):
        self.log.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")

    def _run(self, result_kind="verifier", stderr="", **kwargs):
        script = _write_exec(self.root / "opencode", f"""
import sys
from pathlib import Path
sys.stdout.buffer.write(Path({str(self.log)!r}).read_bytes())
sys.stderr.write({stderr!r})
""")
        state_dir = self.root / "state"
        config = RunnerConfig(state_dir=state_dir, db_path=state_dir / "runner.db",
                              opencode_bin=script)
        return run_cli(self._request(result_kind, **kwargs), config)

    def test_truncated_structured_payload_after_prose_blocks_fallback(self):
        from dataclasses import replace
        from omb_runner.adapters.agy import AgyAdapter
        from omb_runner.adapters.opencode import OpencodeAdapter, read_review_progress

        truncated = '[aside] followed by {"error": "cut'
        event = dict(self.start, type="text", structured_output=truncated, result=self.report,
                     part={"messageID": "m", "text": json.dumps(self.report)})
        self._events(self.start, event, self._finish())
        self.assertFalse(read_review_progress(self.log, final=True).report_is_current)
        self.assertIsNone(OpencodeAdapter().parse_output(self._request(), self.log.read_text(), None)[1])
        envelope = json.dumps({"structured_output": truncated, "result": self.report})
        self.assertIsNone(AgyAdapter().parse_output(replace(self._request(), executor="agy"), envelope, None)[1])

    def test_all_opencode_streams_reject_conflicting_error_channels(self):
        from omb_runner.adapters.opencode import OpencodeAdapter, read_review_progress

        retry = dict(self.start, type="retry", message="HTTP 429")
        for result_kind, payload in (("worker", self.worker), ("verifier", self.report)):
            for key in ("result", "data"):
                with self.subTest(result_kind=result_kind, key=key):
                    event = dict(self.start, type="text", structured_output=payload,
                                 part={"messageID": "m", key: {"is_error": True}})
                    self._events(self.start, retry, event, self._finish())
                    self.assertIsNone(OpencodeAdapter().parse_output(
                        self._request(result_kind), self.log.read_text(), None)[1])
                    self.assertEqual(self._run(result_kind).status, "quota_429")
                    if result_kind == "verifier":
                        with patch("omb_runner.adapters.opencode.EGM_LOG_LIMIT", 1):
                            self.assertIn("429", read_review_progress(self.log, final=True).provider_error)

    def test_metadata_only_event_cannot_complete_prior_worker_text(self):
        retry = dict(self.start, type="retry", message="HTTP 429")
        fragment = dict(self.start, type="text", part={"messageID": "m", "text": "working"})
        metadata = dict(self.start, type="text", data={"tokens": 42}, part={"messageID": "m"})
        self._events(self.start, retry, fragment, metadata, self._finish())
        self.assertEqual(self._run("worker").status, "quota_429")

    def test_provider_diagnostics_use_raw_session_ids(self):
        parent = "ses-\ud800"
        for kind in ("worker", "verifier"):
            for sid, expected in ((parent, "quota_429"), ("ses-?", "invalid_output")):
                with self.subTest(kind=kind, sid=sid):
                    self._events(dict(self.start, sessionID=parent))
                    with self.log.open("a", encoding="utf-8") as out:
                        out.write(json.dumps({"sessionID": sid, "is_error": True,
                                              "message": "HTTP 429"}, indent=2))
                    self.assertEqual(self._run(kind).status, expected)

    def test_egm_completion_uses_raw_message_and_child_ids(self):
        from omb_runner.adapters.opencode import completed_review_jobs, read_review_progress

        child = "child-\ud800"
        message = "msg-\ud800"
        launch = dict(self.start, type="tool_use", part={
            "tool": "subagent", "state": {"status": "completed", "input": {"description": "check"},
                                         "metadata": {"metadata": {"sessionID": child}}}})
        body = dict(self.start, type="text", part={"messageID": message, "text": json.dumps(self.report)})
        self._events(self.start, launch, body, self._finish(message))
        progress = read_review_progress(self.log, final=True)
        for child_id, message_id, expected in (
            (child, message, {"check"}), (child, "msg-?", set()), ("child-?", message, set()),
            ("child-?", "msg-?", set()),
        ):
            with self.subTest(child=child_id, message=message_id):
                synthetic = {"type": "synthetic", "metadata": {
                    "source": "subagent", "childID": child_id, "state": "completed"},
                    "text": f'<background-result kind="subagent" sessionID="{child_id}" state="completed" description="check">'
                            "evidence</background-result>"}
                transcript = {"info": {"id": "parent"}, "messages": [
                    synthetic, {"id": message_id, "type": "assistant"}]}
                self.assertEqual(completed_review_jobs(progress, transcript), expected)

    def test_diagnostics_respect_truncated_and_clipped_record_boundaries(self):
        from omb_runner.opencode_stream import TAIL_BYTES

        start = json.dumps(self.start)
        child = {"sessionID": "child", "is_error": True, "padding": "x" * (TAIL_BYTES * 2),
                 "error": {"is_error": True, "message": "HTTP 429"}}
        for kind in ("worker", "verifier"):
            with self.subTest(kind=kind, boundary="truncated"):
                self.log.write_text(start + '\n{"sessionID":"child","error":\nHTTP 429 Retry-After: 30\n',
                                    encoding="utf-8")
                result = self._run(kind)
                self.assertEqual((result.status, result.retry_after_sec), ("quota_429", 30))
            with self.subTest(kind=kind, boundary="clipped"):
                self.log.write_text(start + "\n" + json.dumps(child, indent=2), encoding="utf-8")
                self.assertEqual(self._run(kind).status, "invalid_output")

    def test_typeless_parent_fragments_and_structured_events_keep_response_history(self):
        body = json.dumps(self.report)
        first = {"sessionID": "parent", "part": {"messageID": "m", "text": body[:12]}}
        last = {"sessionID": "parent", "part": {"messageID": "m", "text": body[12:]}}
        self._events(self.start, first, last, self._finish())
        self.assertEqual(self._run().structured_output, self.report)

        old = dict(first, structured_output=self.report)
        current = {"sessionID": "parent", "messageID": "next",
                   "structured_output": dict(self.report, verdict="fail")}
        self._events(self.start, old, current, old, self._finish("next"))
        self.assertEqual(self._run().structured_output, current["structured_output"])

    def test_resumed_stream_requires_parent_attribution_for_response_text(self):
        from omb_runner.adapters.opencode import OpencodeAdapter

        self._events({"type": "text", "part": {"messageID": "m", "text": json.dumps(self.report)}},
                     self._finish())
        self.assertIsNone(OpencodeAdapter().parse_output(
            self._request(resume_session_id="parent"), self.log.read_text(), None)[1])
        self.assertEqual(self._run(resume_session_id="parent").status, "invalid_output")

    def test_unicode_line_separator_inside_jsonl_text_does_not_split_record(self):
        worker = dict(self.worker, test_summary="first\u2028second")
        text = json.dumps(worker, ensure_ascii=False)
        middle = len(text) // 2
        body = [dict(self.start, type="text", part={"messageID": "m", "text": fragment})
                for fragment in (text[:middle], text[middle:])]
        self.log.write_text("".join(json.dumps(event, ensure_ascii=False) + "\n"
                                    for event in (self.start, *body, self._finish())), encoding="utf-8")
        self.assertEqual(self._run("worker").structured_output, worker)

    def test_overflow_preserves_wait_state_and_superseded_key_after_whitespace(self):
        from omb_runner.adapters.opencode import read_review_progress

        retry = dict(self.start, type="retry", message="HTTP 429")
        body = dict(self.start, type="text", part={"messageID": "m", "text": json.dumps(self.report)})
        wait = dict(self.start, type="background_wait", jobs=[])
        newer = dict(self.start, type="text", part={"messageID": "newer", "text": "  "})
        for events, limit, recovered in (
            ((body, wait, self._finish()), 3, True),
            ((body, newer, body, self._finish()), 4, False),
        ):
            with self.subTest(recovered=recovered):
                self._events(self.start, retry, *events)
                expected = read_review_progress(self.log, final=True).provider_error
                self.assertEqual(expected is None, recovered)
                with patch("omb_runner.adapters.opencode.EGM_RECORD_LIMIT", limit):
                    self.assertEqual(read_review_progress(self.log, final=True).provider_error, expected)

    def test_verifier_overflow_does_not_reactivate_superseded_response(self):
        from omb_runner.adapters.opencode import read_review_progress

        retry = dict(self.start, type="retry", message="HTTP 429")
        first = dict(self.start, type="text", part={"messageID": "m", "text": "first"})
        large = dict(self.start, type="text", part={"messageID": "large", "text": "x" * 350})
        self._events(self.start, retry, first, large, large, first, self._finish())
        with patch("omb_runner.adapters.opencode.EGM_EVENT_LIMIT", 512):
            progress = read_review_progress(self.log, final=True)
        self.assertIn("429", progress.provider_error or "")

    def test_successful_egm_exit_with_missing_evidence_ignores_startup_auth_warning(self):
        self._events(self.start)
        result = self._run(stderr="MCP server unavailable: authentication required\n",
                           egm_required_jobs=("check",), egm_checked_sha="a")
        self.assertEqual((result.status, result.error_detail),
                         ("invalid_output", "egm_required_jobs_unverified"))

    def test_worker_record_and_verifier_single_envelope_use_16mib_parse_limit(self):
        padding = "x" * (1024 * 1024 + 1)
        worker = dict(self.worker, test_summary=padding)
        event = dict(self.start, type="text", part={"messageID": "m", "text": json.dumps(worker)})
        self._events(self.start, event, self._finish())
        with self.subTest(kind="worker"):
            self.assertTrue(self._run("worker").structured_output == worker)
        report = dict(self.report, evidence=[padding])
        self._events({"structured_output": report})
        with self.subTest(kind="verifier"):
            self.assertTrue(self._run().structured_output == report)

    def test_prose_brackets_with_json_literal_prefixes_do_not_hide_report(self):
        from omb_runner.adapters.opencode import read_review_progress

        for label in ("note", "trueish", "falsehood", "NaNometer", "InfinityLabel"):
            with self.subTest(label=label):
                text = f"[{label}: {{foo}}]\n" + json.dumps(self.report)
                self._events(self.start, dict(self.start, type="text",
                             part={"messageID": "m", "text": text}), self._finish())
                self.assertEqual(read_review_progress(self.log, final=True).report, self.report)

    def test_json_search_decodes_only_bounded_candidate_spans(self):
        from omb_runner.envelope import extract_json_objects

        source = '[0, note]\n[1, "a]b"]\n' * 2000 + json.dumps(self.report)
        decode = json.JSONDecoder.raw_decode
        lengths = []

        def trace(decoder, text, *args):
            lengths.append(len(text))
            return decode(decoder, text, *args)

        with patch.object(json.JSONDecoder, "raw_decode", trace):
            self.assertEqual(extract_json_objects(source), [self.report])
        self.assertLessEqual(sum(lengths), len(source))


if __name__ == "__main__":
    unittest.main()
