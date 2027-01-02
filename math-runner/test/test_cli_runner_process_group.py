"""Regression: math cli_runner must terminate the process group on BaseException."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import helpers
from math_runner.adapters import CliRequest
from math_runner.cli_runner import run_cli
from math_runner.config import MathRunnerConfig


class ScratchWorkspaceTests(unittest.TestCase):
    def test_python_worker_uses_the_suite_interpreter(self):
        with tempfile.TemporaryDirectory() as directory:
            worker = helpers.write_executable(
                Path(directory) / "worker", "#!/usr/bin/env python3\nimport sys\nprint(sys.executable)\n",
            )
            self.assertEqual(subprocess.check_output([worker], text=True, timeout=5).strip(), sys.executable)

    def test_scratch_cleanup_tolerates_a_concurrent_creator_or_remover(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            rmdir = Path.rmdir
            for create in (True, False):
                scratch = root / (".create" if create else ".remove")
                with self.subTest(create=create), patch.object(helpers, "TEST_ROOT", root), \
                        patch.object(helpers, "SCRATCH_ROOT", scratch):
                    case = helpers.make_case_dir()
                    peer = scratch / "peer"

                    def interleave(path):
                        if path == scratch:
                            if create:
                                peer.mkdir()
                            else:
                                rmdir(path)
                        rmdir(path)

                    with patch.object(Path, "rmdir", interleave):
                        helpers.cleanup_tree_with_unlink(case)
                    self.assertFalse(case.exists())
                    self.assertEqual(peer.is_dir(), create)
                    if create:
                        helpers.cleanup_tree_with_unlink(peer)


class CliRunnerProcessGroupTests(unittest.TestCase):
    def test_codex_not_reading_prompt_cannot_outlive_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            binary = root / "codex"
            binary.write_text(f"#!{sys.executable} -B\nimport time\ntime.sleep(2)\n")
            binary.chmod(0o755)
            req = CliRequest(run_id="deadline", step_name="exec", repo_root=str(root),
                             executor="codex", model="test", effort=None, prompt="x" * 1_000_000,
                             timeout_sec=1)
            result = run_cli(req, MathRunnerConfig(state_dir=root / "state", codex_bin=str(binary)))
            self.assertEqual(result.status, "timed_out")
            self.assertNotEqual(result.exit_code, 0)

    def _run_events(self, executor, events, code=0):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stream = root / "events"
            stream.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events))
            binary = root / executor
            binary.write_text(f"#!/bin/sh\ncat events\nexit {code}\n")
            binary.chmod(0o755)
            cfg = MathRunnerConfig(state_dir=root / "state", **{f"{executor}_bin": str(binary)})
            req = CliRequest(run_id="events", step_name="exec", repo_root=str(root),
                             executor=executor, model="test/model", effort=None, prompt="work")
            return run_cli(req, cfg)

    def test_codex_prompt_session_survives_large_tool_output(self):
        events = [dict(type="thread.started", thread_id="parent"),
                  dict(type="tool", output="x" * 70000),
                  dict(status="needs_input", question="scope?")]
        result = self._run_events("codex", events)
        self.assertEqual(result.status, "needs_input")
        self.assertEqual(result.session_id, "parent")
        with patch("math_runner.cli_runner.MAX_PARSE_STDOUT_BYTES", 1024, create=True):
            result = self._run_events("codex", events)
        self.assertEqual(result.session_id, "parent")
        self.assertEqual(result.status, "needs_input")

    def test_jsonl_questions_keep_unicode_line_separators(self):
        for executor in ("agy", "codex"):
            with self.subTest(executor=executor):
                result = self._run_events(executor, [
                    dict(session_id="one"),
                    dict(status="needs_input", summary="first\u2028second", question="a\u2029b")])
                self.assertEqual(result.status, "needs_input")
                self.assertEqual(result.structured_output["question"], "a\u2029b")

    def test_explicit_error_cannot_request_approval_or_report_success(self):
        question = dict(status="needs_input", question="continue?")
        for executor in ("agy", "codex"):
            for error in (dict(is_error=True, result=question),
                          dict(status="error", structured_output=json.dumps(question)),
                          dict(is_error=True, status="completed", summary="obsolete"),
                          dict(result=dict(is_error=True, **question))):
                with self.subTest(executor=executor, error=error):
                    result = self._run_events(executor, [question, error])
                    self.assertEqual(result.status, "invalid_output")
                    self.assertIsNone(result.structured_output)
            result = self._run_events(executor, [dict(status="error", message="429 Retry-After: 40", result=question)])
            self.assertEqual(result.status, "quota_429")
            self.assertIsNone(result.structured_output)

    def test_codex_item_error_takes_precedence_over_sibling_result(self):
        error = json.dumps(dict(status="error", message="authentication failed"))
        event = dict(item=dict(content=[dict(text=error)]), result=dict(status="needs_input", question="retry?"))
        result = self._run_events("codex", [event])
        self.assertEqual(result.status, "auth_error")
        self.assertIsNone(result.structured_output)

    def test_codex_terminal_failure_is_not_quota_text_from_a_tool(self):
        result = self._run_events("codex", [
            dict(type="item.completed", item=dict(type="command_execution", output="HTTP 429")),
            dict(type="turn.failed", error=dict(message="review stopped")),
        ], 1)
        self.assertEqual(result.status, "nonzero_exit")

    def test_opencode_child_error_is_not_a_parent_cooldown(self):
        for code in (1, 0):
            with self.subTest(code=code):
                result = self._run_events("opencode", [
                    dict(type="step_start", sessionID="parent"),
                    dict(status="error", sessionID="child", message="429 Retry-After: 10s")], code)
                self.assertEqual(result.session_id, "parent")
                self.assertEqual(result.status, "nonzero_exit" if code else "invalid_output")
                self.assertIsNone(result.retry_after_sec)

    def test_opencode_serialized_structured_question_reaches_worker(self):
        question = dict(status="needs_input", question="which file?")
        result = self._run_events("opencode", [
            dict(type="step_start", sessionID="parent"),
            dict(type="text", sessionID="parent", structured_output=json.dumps(question)),
            dict(type="step_finish", sessionID="parent", part={"reason": "stop"})])
        self.assertEqual(result.status, "needs_input")
        self.assertEqual(result.structured_output["question"], "which file?")

    def test_reused_attempt_ignores_previous_worker_result(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mock = root / "codex"
            mock.write_text(f"#!{sys.executable} -B\nprint('{{}}')\n")
            mock.chmod(0o755)
            msg = root / "exec-attempt-1.last-message.json"
            previous = '{"status":"blocked","summary":"earlier attempt"}'
            msg.write_text(previous)
            req = CliRequest(run_id="same", step_name="exec", repo_root=str(root),
                             executor="codex", model="test", effort=None, prompt="work", log_dir=str(root))
            result = run_cli(req, MathRunnerConfig(state_dir=root / "state", codex_bin=str(mock)))
            self.assertEqual(result.structured_output["summary"], "cli_exited_0")
            self.assertEqual(msg.read_text(), previous)
            self.assertNotEqual(Path(result.stdout_log_path).name, "exec-attempt-1.stdout.log")

    def test_run_cli_terminates_process_group_on_wait_keyboard_interrupt(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pid_file = root / "leader.pid"
            worker_file = root / "worker.pid"
            missed = root / "worker-survived"
            bin_path = root / "mock-opencode"
            bin_path.write_text(
                f"#!{sys.executable} -B\n"
                "import os, signal, subprocess, sys, time\n"
                "from pathlib import Path\n"
                "worker = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(30)'])\n"
                "signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))\n"
                "try:\n"
                "    Path('worker.pid').write_text(str(worker.pid))\n"
                "    Path('leader.tmp').write_text(str(os.getpid()))\n"
                "    os.replace('leader.tmp', 'leader.pid')\n"
                "    time.sleep(30)\n"
                "finally:\n"
                "    try:\n"
                "        worker.wait(timeout=2)\n"
                "    except subprocess.TimeoutExpired:\n"
                "        Path('worker-survived').touch()\n"
                "        worker.kill()\n"
                "        worker.wait()\n",
                encoding="utf-8",
            )
            bin_path.chmod(0o755)
            cfg = MathRunnerConfig(state_dir=root / "state", opencode_bin=str(bin_path))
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
                            self.assertEqual(int(pid_file.read_text()), proc.pid)
                            worker = int(worker_file.read_text())
                            self.assertNotEqual(worker, proc.pid)
                            self.assertEqual(os.getpgid(worker), proc.pid)
                            break
                    except (OSError, ValueError):
                        pass
                    if proc is not None and proc.poll() is not None:
                        raise AssertionError(f"child exited early ({proc.returncode}) before writing pid file")
                    time.sleep(0.02)
                else:
                    raise AssertionError("child did not write pid file before interrupt")
                raise KeyboardInterrupt

            with patch("math_runner.cli_runner._wait_group", side_effect=interrupted_wait):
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
            self.assertFalse(missed.exists(), "only the leader was signalled")


if __name__ == "__main__":
    unittest.main()
