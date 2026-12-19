import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from contextlib import redirect_stdout

from omb_runner.adapters import CliRequest
from omb_runner.adapters.opencode import OpencodeAdapter, read_review_progress, worker_output
from omb_runner.opencode_stream import diagnostic_tail


def _events(*events):
    return "".join(json.dumps(e) + "\n" for e in events)


def _start(sid="parent"):
    return {"type": "step_start", "sessionID": sid}


def _text(text, mid="m1"):
    return {"type": "text", "sessionID": "parent", "part": {"messageID": mid, "id": "p1", "text": text}}


def _finish(mid="m1"):
    return {"type": "step_finish", "sessionID": "parent", "part": {"messageID": mid, "reason": "stop"}}


class RecoveredRetryTests(unittest.TestCase):
    def _write(self, root, *events):
        path = Path(root) / "log"
        path.write_text(_events(*events))
        return path

    def test_mid_step_recovered_429_retry_clears_failure(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._write(root, _start(),
                               {"type": "retry", "sessionID": "parent", "message": "429 Retry-After: 5"},
                               _text("Finished."), _finish())
            parent, output, failure = worker_output(path)
            self.assertEqual(parent, "parent")
            self.assertIsNone(failure)
            self.assertIn("Finished.", output)

    def test_pre_parent_recovered_retry_clears_failure(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._write(root,
                               {"type": "retry", "sessionID": "parent", "message": "temporary connection reset"},
                               _start(), _text("Done."), _finish())
            _, output, failure = worker_output(path)
            self.assertIsNone(failure)
            self.assertIn("Done.", output)

    def test_unrecovered_retry_is_preserved(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._write(root, _start(),
                               {"type": "retry", "sessionID": "parent", "message": "429 Retry-After: 5"})
            _, output, failure = worker_output(path)
            self.assertEqual(output, "")
            self.assertIn("429", failure)

    def test_terminal_error_after_retry_is_preserved(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._write(root, _start(),
                               {"type": "retry", "sessionID": "parent", "message": "429"},
                               _text("partial"),
                               {"type": "error", "sessionID": "parent", "message": "boom"},
                               _text("more", mid="m2"), _finish(mid="m2"))
            _, _, failure = worker_output(path)
            self.assertIn("boom", failure)

    def test_review_progress_recovered_retry_with_non_json_text_clears(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._write(root, _start(),
                               {"type": "retry", "sessionID": "parent", "message": "429 Retry-After: 5"},
                               _text("not json at all"), _finish())
            progress = read_review_progress(path, final=True)
            self.assertIsNone(progress.provider_error)
            self.assertIsNone(progress.report)

    def test_review_progress_unrecovered_retry_preserved(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._write(root, _start(),
                               {"type": "retry", "sessionID": "parent", "message": "429 Retry-After: 5"})
            progress = read_review_progress(path, final=True)
            self.assertIn("429", progress.provider_error)

    def test_review_progress_terminal_error_preserved_after_text(self):
        with tempfile.TemporaryDirectory() as root:
            path = self._write(root, _start(),
                               {"type": "retry", "sessionID": "parent", "message": "429"},
                               _text("partial"),
                               {"type": "error", "sessionID": "parent", "message": "boom"},
                               _text("more", mid="m2"), _finish(mid="m2"))
            progress = read_review_progress(path, final=True)
            self.assertIn("boom", progress.provider_error)


class EnvelopeParityTests(unittest.TestCase):
    def test_runner_adapter_accepts_structured_output_and_data_keys(self):
        result = {"status": "completed", "changed_files": [], "commit_sha": None,
                  "test_summary": "ok", "remaining_issues": [], "question": None}
        req = CliRequest(run_id="r", step_name="work", repo_root=".", executor="opencode",
                         model="opencode/test", effort="default", prompt="test", result_kind="worker")
        for key in ("structuredOutput", "data"):
            with self.subTest(key=key):
                payload = json.dumps({key: result})
                self.assertEqual(OpencodeAdapter().parse_output(req, payload, None)[1], result)


class NonUtf8EncodingTests(unittest.TestCase):
    def test_push_gate_fingerprint_handles_surrogateescape_path(self):
        from omb_runner.push_gate import _compute_spec_change_fingerprint
        with tempfile.TemporaryDirectory() as root:
            raw_name = b"spec-\xff.md"
            try:
                fd = os.open(os.path.join(os.fsencode(root), raw_name), os.O_CREAT | os.O_WRONLY)
                os.write(fd, b"protected")
                os.close(fd)
            except OSError:
                pass  # APFS rejects non-UTF-8 names; missing-path branch still encodes rel
            rel = os.fsdecode(raw_name)
            first = _compute_spec_change_fingerprint(root, [rel])
            second = _compute_spec_change_fingerprint(root, [rel])
            self.assertEqual(first, second)
            self.assertEqual(len(first), 64)

    def test_cli_emit_handles_surrogateescape_payload(self):
        from omb_runner.cli import _emit
        payload = {"status": "ok", "changed_paths": [os.fsdecode(b"bad-\xff.txt")]}
        buf = io.StringIO()
        with redirect_stdout(buf):
            _emit(payload)
        text = buf.getvalue()
        text.encode("utf-8")  # must not raise
        self.assertEqual(json.loads(text)["changed_paths"], payload["changed_paths"])

    def test_diagnostic_tail_missing_file_returns_empty(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(diagnostic_tail(Path(root) / "missing"), "")

    def test_gui_artifact_hash_handles_nonutf8_names(self):
        from omb_runner.gui_backends import compute_artifact_id
        with tempfile.TemporaryDirectory() as root:
            sub = Path(root) / "art"
            sub.mkdir()
            try:
                fd = os.open(os.path.join(os.fsencode(sub), b"f-\xff.bin"), os.O_CREAT | os.O_WRONLY)
            except OSError as exc:
                self.skipTest(f"filesystem rejects non-UTF-8 names: {exc}")
            os.write(fd, b"data")
            os.close(fd)
            digest = compute_artifact_id(sub)
            self.assertEqual(digest, compute_artifact_id(sub))
            self.assertTrue(digest.startswith("sha256:"))


if __name__ == "__main__":
    unittest.main()
