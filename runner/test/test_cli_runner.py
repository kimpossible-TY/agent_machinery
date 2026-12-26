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

        def run_case(root, events, required=(), *, stop=True, finder=False, finish_after_grace=False, early=False, midpoint=None):
            # The child emits a new wait event inside the grace period. It must
            # not reset the absolute deadline.
            later_events = reply(report) if finish_after_grace else [wait]
            followup = "".join(f"print({json.dumps(item)!r}, flush=True)\n" for item in later_events)
            bin_path = _write_exec(root / "mock-opencode", (
                "import time\n"
                + "".join(f"print({json.dumps(item)!r}, flush=True)\n" for item in events)
                + "time.sleep(2)\n" + followup + ("time.sleep(60)\n" if stop else "")
            ))
            cfg = RunnerConfig(state_dir=root / "state", opencode_bin=bin_path, block_on_critical_memory_pressure=False)
            req = CliRequest(
                run_id="egm-test", step_name="verify:code-reviewer:finder1" if finder else "verify:docs-auditor:egm:codebase-details",
                repo_root=str(root), executor="opencode", model="test/model", effort=None, prompt="verify",
                read_only=True, result_kind="verifier", timeout_sec=6 if early else 1.5,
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

            result, log = run_case(root, [start, launch, *reply(report), wait], ("check docs",))
            self.assertEqual((result.status, result.error_detail), ("timed_out", EGM_DEADLINE_UNVERIFIED))
            self.assertEqual(result.structured_output, report)
            self.assertEqual(log.count("egm_grace_granted"), 1)

            result, log = run_case(root, [start, launch, wait], ("check docs",), stop=False, finish_after_grace=True)
            self.assertEqual(result.status, "ok")
            self.assertEqual(result.exit_code, 0)
            self.assertEqual(result.structured_output, report)
            self.assertEqual(log.count("egm_grace_granted"), 1)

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
            with patch.dict(os.environ, base_env, clear=False):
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
                        env_overrides=(("CUSTOM_KEY", "from-req"),),
                    ),
                    cfg_exec,
                )
            self.assertEqual(res.status, "ok")
            captured = json.loads(env_dump.read_text(encoding="utf-8"))
            self.assertEqual(captured["CUSTOM_KEY"], "from-req")
            self.assertIn("aws-mcp", json.loads(captured["OPENCODE_CONFIG_CONTENT"])["mcp"])

    def test_opencode_bedrock_expired_session_classified_as_auth_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mock_opencode = _write_exec(
                root / "mock-opencode-auth",
                """
import json, sys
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


if __name__ == "__main__":
    unittest.main()
