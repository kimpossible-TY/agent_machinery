from datetime import datetime
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
import unittest

from omb_runner.adapters import CliRequest
from omb_runner.cli_runner import parse_retry_after_sec, run_cli
from omb_runner.config import RunnerConfig


def _write_exec(path: Path, body: str) -> str:
    path.write_text("#!/opt/homebrew/bin/python3 -B\n" + body, encoding="utf-8")
    path.chmod(0o755)
    return str(path)


class CliRunnerTests(unittest.TestCase):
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
print(json.dumps({{"type": "step_finish", "sessionID": "ses_real_1"}}))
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


if __name__ == "__main__":
    unittest.main()
