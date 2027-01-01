"""Per-quota-group flock queue serialization and transient transport error retry/fallback tests."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from runner_test_case import IsolatedRunnerTestCase
from unittest.mock import patch

from omb_runner import cli_runner, state_machine, store
from omb_runner.adapters.base import CliRequest, CliResult
from omb_runner.config import RunnerConfig


def _write_exec_script(path: Path, body: str) -> Path:
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


class QuotaGroupQueueAndTransientTests(IsolatedRunnerTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_serialized_quota_group_queues_concurrent_runs(self):
        events_file = self.root / "events.log"
        # Fake opencode script that logs start/end timestamps and emits valid worker JSON.
        script = _write_exec_script(
            self.root / "fake-opencode",
            f"""
python3 - "$*" <<'PY'
import json, pathlib, sys, time
events = pathlib.Path({str(events_file)!r})
tag = sys.argv[1][-12:]
with events.open("a", encoding="utf-8") as f:
    f.write(f"START {{time.time():.6f}} {{tag}}\\n")
time.sleep(0.15)
with events.open("a", encoding="utf-8") as f:
    f.write(f"END {{time.time():.6f}} {{tag}}\\n")
print(json.dumps({{"type": "step_start", "sessionID": "ses_q"}}))
print(json.dumps({{
    "type": "text",
    "sessionID": "ses_q",
    "part": {{"text": json.dumps({{
        "status": "completed",
        "changed_files": [],
        "commit_sha": None,
        "test_summary": "ok",
        "remaining_issues": [],
        "question": None,
    }})}}
}}))
print(json.dumps({{"type": "step_finish", "sessionID": "ses_q", "part": {{"reason": "stop"}}}}))
PY
""",
        )
        cfg = RunnerConfig(
            state_dir=self.root / "state",
            opencode_bin=str(script),
            serialized_quota_groups=("aws-bedrock",),
        )

        def invoke(idx: int):
            req = CliRequest(
                run_id=f"q-{idx}",
                step_name="exec",
                repo_root=str(self.root),
                executor="opencode",
                model="amazon-bedrock/global.amazon.ergo-1.0",
                effort="default",
                prompt=f"prompt-run-{idx}",
                quota_group="aws-bedrock",
            )
            return cli_runner.run_cli(req, cfg)

        with ThreadPoolExecutor(max_workers=2) as pool:
            r1, r2 = list(pool.map(invoke, (1, 2)))

        self.assertEqual(r1.status, "ok")
        self.assertEqual(r2.status, "ok")
        lines = [ln.split() for ln in events_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(lines), 4)
        # Strictly non-overlapping: first run must END before second run STARTs, with matching tags.
        self.assertEqual([ln[0] for ln in lines], ["START", "END", "START", "END"])
        self.assertEqual(lines[0][2], lines[1][2])
        self.assertEqual(lines[2][2], lines[3][2])
        self.assertNotEqual(lines[0][2], lines[2][2])
        self.assertLessEqual(float(lines[1][1]), float(lines[2][1]))
        self.assertTrue((self.root / "state" / "locks" / "qg-aws-bedrock.lock").exists())

    def test_provider_failure_transient_classification_without_duplicate_regex(self):
        from omb_runner import provider_diagnostics
        # The unused duplicate TRANSIENT_ERR_RE was removed after a full
        # caller check; transport and coded-5xx classification are preserved.
        self.assertFalse(hasattr(provider_diagnostics, "TRANSIENT_ERR_RE"))
        self.assertEqual(provider_diagnostics.provider_failure("ECONNRESET socket hang up")[0],
                         "transient_error")
        self.assertEqual(provider_diagnostics.provider_failure("socket connection was closed unexpectedly")[0],
                         "transient_error")
        self.assertEqual(provider_diagnostics.provider_failure("502 Bad Gateway")[0],
                         "transient_error")
        self.assertEqual(provider_diagnostics.provider_failure("504 Gateway Timeout")[0],
                         "transient_error")
        self.assertIsNone(provider_diagnostics.provider_failure("502"))
        self.assertIsNone(provider_diagnostics.provider_failure("Service Unavailable"))

    def test_econnreset_classified_as_transient_error_but_429_wins_when_both_present(self):
        script_reset = _write_exec_script(
            self.root / "fake-reset",
            """printf '%s\\n' '{"type":"error","error":{"type":"unknown","message":"Transport: ECONNRESET: The socket connection was closed unexpectedly"}}'
exit 1""",
        )
        script_429_and_reset = _write_exec_script(
            self.root / "fake-429-reset",
            """printf '%s\\n' '{"type":"retry","error":{"type":"provider.rate-limit","message":"Too many requests","status":429}}'
printf '%s\\n' '{"type":"error","error":{"type":"unknown","message":"Transport: ECONNRESET: The socket connection was closed unexpectedly"}}'
exit 1""",
        )
        req = CliRequest(
            run_id="r-trans",
            step_name="exec",
            repo_root=str(self.root),
            executor="opencode",
            model="amazon-bedrock/global.amazon.ergo-1.0",
            effort="default",
            prompt="hello",
            quota_group="aws-bedrock",
        )
        res_reset = cli_runner.run_cli(req, RunnerConfig(state_dir=self.root / "s1", opencode_bin=str(script_reset)))
        self.assertEqual(res_reset.status, "transient_error")
        self.assertEqual(res_reset.error_detail, "transient_transport_error")

        res_429 = cli_runner.run_cli(req, RunnerConfig(state_dir=self.root / "s2", opencode_bin=str(script_429_and_reset)))
        self.assertEqual(res_429.status, "quota_429")

    def test_executing_transient_error_retries_once_then_falls_back_without_readiness_block(self):
        conn = store.connect(self.root / "runner.sqlite3")
        self.addCleanup(conn.close)
        cands = [
            {
                "id": "opencode-ergo",
                "executor": "opencode",
                "model": "amazon-bedrock/global.amazon.ergo-1.0",
                "effort": "default",
                "environment": "local",
                "quota_group": "aws-bedrock",
            },
            {
                "id": "agy-neon-high",
                "executor": "agy",
                "model": "gemini-4-neon-high",
                "effort": "high",
                "environment": "local",
                "quota_group": "google-primary",
            },
        ]
        run = store.create_run(
            conn,
            run_id="run-transient",
            plan_id="p",
            task_id="t",
            repo_root=str(self.root),
            base_sha="a" * 40,
            max_retries=2,
            context={
                "task_snapshot": {"goal": "g", "write_paths": ["a.py"], "acceptance": ["ok"], "verification": []},
                "selector_input": {"goal": "g", "acceptance": ["ok"], "required_tools": ["repository", "shell"]},
                "catalog_path": str(self.root / "catalog.json"),
                "candidates": cands,
                "active_candidate_idx": 0,
                "readiness_path": str(self.root / "readiness.json"),
            },
            now=1000,
        )
        for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
            run = store.commit_step(conn, run["run_id"], next_state=st, reason="fixture", context=run["context"], now=1000)

        cfg = RunnerConfig(state_dir=self.root / "state")
        transient_res = CliResult(
            status="transient_error",
            exit_code=1,
            session_id="ses_ergo_1",
            structured_output=None,
            stdout_log_path="",
            stderr_log_path="",
            error_detail="transient_transport_error",
            retry_after_sec=None,
        )
        with patch.object(state_machine, "run_cli", return_value=transient_res), \
             patch.object(state_machine.integrations, "check_candidates", return_value=(0, {"candidates": cands}, "")), \
             patch.object(state_machine.integrations, "update_readiness") as mock_readiness:
            # 1st transient error -> retries same candidate (active_candidate_idx stays 0, session preserved).
            after1 = state_machine._handle_executing(conn, cfg, run, lambda: 1001)
            self.assertEqual(after1["state"], "EXECUTING")
            self.assertEqual(after1["context"]["active_candidate_idx"], 0)
            self.assertEqual(after1["context"]["transient_retries"], {"opencode-ergo": 1})
            self.assertEqual(after1["context"]["resume_sessions"], {"opencode-ergo": "ses_ergo_1"})
            mock_readiness.assert_not_called()

            # 2nd transient error on same candidate -> falls back to next candidate without blocking readiness.
            after2 = state_machine._handle_executing(conn, cfg, after1, lambda: 1002)
            self.assertEqual(after2["state"], "EXECUTING")
            self.assertEqual(after2["context"]["active_candidate_idx"], 1)
            restarted = {**after2["context"], "active_candidate_idx": 0}
            self.assertEqual(state_machine._pick_next_candidate(restarted)[0], 1)
            pin = {"role": "code-reviewer", "profile": cands[0]["id"]}
            self.assertEqual(state_machine._pick_verifier_candidate(restarted, pin), cands[0])
            self.assertEqual(after2["context"].get("blocked_quota_groups", []), [])
            mock_readiness.assert_not_called()

    def test_config_from_env_parses_serialized_quota_groups(self):
        with patch.dict(os.environ, {"OMB_SERIALIZED_QUOTA_GROUPS": "aws-bedrock, custom-api"}):
            cfg = RunnerConfig.from_env(state_dir=self.root / "state")
            self.assertEqual(cfg.serialized_quota_groups, ("aws-bedrock", "custom-api"))
        with patch.dict(os.environ, {"OMB_SERIALIZED_QUOTA_GROUPS": ""}):
            cfg = RunnerConfig.from_env(state_dir=self.root / "state")
            self.assertEqual(cfg.serialized_quota_groups, ())

    def test_config_from_env_parses_max_timeout_fallbacks(self):
        with patch.dict(os.environ, {"OMB_MAX_TIMEOUT_FALLBACKS": "0"}):
            cfg = RunnerConfig.from_env(state_dir=self.root / "state")
            self.assertEqual(cfg.max_timeout_fallbacks, 0)
        with patch.dict(os.environ, {"OMB_MAX_TIMEOUT_FALLBACKS": "3"}):
            cfg = RunnerConfig.from_env(state_dir=self.root / "state")
            self.assertEqual(cfg.max_timeout_fallbacks, 3)
        with patch.dict(os.environ, {"OMB_MAX_TIMEOUT_FALLBACKS": "-1"}):
            with self.assertRaises(ValueError):
                RunnerConfig.from_env(state_dir=self.root / "state")

    def test_initial_selector_quota_resume_reenters_plan_before_execution(self):
        conn = store.connect(self.root / "initial.sqlite3")
        self.addCleanup(conn.close)
        ctx = {"task_snapshot": {}, "selector_input": {"task_id": "t", "goal": "math"},
               "catalog_path": "catalog.json", "selector_state_path": "sel.db"}
        store.create_run(conn, run_id="initial", plan_id="p", task_id="t", repo_root=str(self.root),
                         base_sha="b" * 40, max_retries=2, now=1000, context=ctx)
        run = store.commit_step(conn, "initial", next_state="PLAN_VALIDATED", reason="fixture", context=ctx, now=1000)
        cfg = RunnerConfig(state_dir=self.root / "state")
        with patch.object(state_machine.integrations, "recommend_model", return_value=(
            2, {"status": "unavailable", "quota_resets": [1500]}, "",
        )):
            after = state_machine._handle_plan_validated(conn, cfg, run, lambda: 1000)
        self.assertEqual((after["state"], after["resume_after"]), ("PAUSED_QUOTA", 1500))
        with patch.object(state_machine, "drive"):
            state_machine.resume_run(conn, cfg, "initial", now_fn=lambda: 1500)
        self.assertEqual(store.load_run(conn, "initial")["state"], "PLAN_VALIDATED")

    def test_selector_timeout_returns_a_recordable_failure(self):
        cfg = RunnerConfig(state_dir=self.root / "state")
        ctx = {"catalog_path": "catalog", "readiness_path": "ready"}
        tools = state_machine.integrations
        with patch.object(tools.subprocess, "run", side_effect=subprocess.TimeoutExpired("selector", 60)):
            for response in (tools.check_candidates(cfg, "packet", "catalog", None, 1000),
                             tools.fixed_review_snapshot(cfg, ctx, 1000, "output")):
                self.assertEqual(response, (124, None, "json_tool_timeout"))

    def test_auth_failure_waits_for_later_worker_group(self):
        conn = store.connect(self.root / "auth.sqlite3")
        self.addCleanup(conn.close)
        cands = [dict(id=g, executor="agy", model="test", effort="high", environment="local", quota_group=g)
                 for g in ("a", "b")]
        run = store.create_run(conn, run_id="auth", plan_id="p", task_id="t", repo_root=str(self.root),
                               base_sha="b" * 40, max_retries=2, now=1000, context={
            "task_snapshot": {"goal": "g", "write_paths": [], "acceptance": ["ok"], "verification": []},
            "selector_input": {"goal": "g"}, "catalog_path": "catalog.json", "candidates": cands,
            "runtime_cooldowns": {"a": 1100, "b": 1200}, "blocked_quota_groups": ["a", "b"],
        })
        for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
            run = store.commit_step(conn, "auth", next_state=st, reason="fixture", context=run["context"], now=1000)
        cfg = RunnerConfig(state_dir=self.root / "state")
        failed = CliResult("auth_error", 1, None, None, "", "", "auth", None)
        with patch.object(state_machine.integrations, "check_candidates", side_effect=[
            (0, {"candidates": cands[:1]}, ""),
            (0, {"candidates": cands[1:]}, ""),
        ]), patch.object(
            state_machine, "run_cli", return_value=failed,
        ):
            after = state_machine._handle_executing(conn, cfg, run, lambda: 1100)
        self.assertEqual((after["state"], after["resume_after"]), ("PAUSED_QUOTA", 1200))

    def test_executing_timeout_falls_back_prefers_diff_executor_on_zero_output_and_caps(self):
        conn = store.connect(self.root / "runner-timeout.sqlite3")
        self.addCleanup(conn.close)
        cands = [
            {
                "id": "opencode-ergo",
                "executor": "opencode",
                "model": "amazon-bedrock/global.amazon.ergo-1.0",
                "effort": "default",
                "environment": "local",
                "quota_group": "aws-bedrock",
            },
            {
                "id": "opencode-hydrogen-high",
                "executor": "opencode",
                "model": "google/antigravity-gemini-4-hydrogen-high",
                "effort": "model-defined",
                "environment": "local",
                "quota_group": "google-primary",
            },
            {
                "id": "agy-neon-high",
                "executor": "agy",
                "model": "gemini-4-neon-high",
                "effort": "high",
                "environment": "local",
                "quota_group": "google-primary",
            },
        ]
        run = store.create_run(
            conn,
            run_id="run-timeout-fallback",
            plan_id="p",
            task_id="t",
            repo_root=str(self.root),
            base_sha="b" * 40,
            max_retries=2,
            context={
                "task_snapshot": {"goal": "g", "write_paths": ["a.py"], "acceptance": ["ok"], "verification": []},
                "selector_input": {"goal": "g", "acceptance": ["ok"], "required_tools": ["repository", "shell"]},
                "catalog_path": str(self.root / "catalog.json"),
                "candidates": cands,
                "active_candidate_idx": 0,
                "readiness_path": str(self.root / "readiness.json"),
            },
            now=2000,
        )
        for st in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
            run = store.commit_step(conn, run["run_id"], next_state=st, reason="fixture", context=run["context"], now=2000)

        empty_out = self.root / "empty.stdout.log"
        empty_err = self.root / "empty.stderr.log"
        empty_out.write_text("", encoding="utf-8")
        empty_err.write_text("", encoding="utf-8")
        partial_out = self.root / "partial.stdout.log"
        partial_out.write_text("partial progress\n", encoding="utf-8")

        zero_timeout_res = CliResult(
            status="timed_out",
            exit_code=-9,
            session_id=None,
            structured_output=None,
            stdout_log_path=str(empty_out),
            stderr_log_path=str(empty_err),
            error_detail="cli_timeout_expired",
            retry_after_sec=None,
        )
        partial_timeout_res = CliResult(
            status="timed_out",
            exit_code=143,
            session_id="ses_partial",
            structured_output=None,
            stdout_log_path=str(partial_out),
            stderr_log_path=str(empty_err),
            error_detail="cli_timeout_expired",
            retry_after_sec=None,
        )

        cfg = RunnerConfig(state_dir=self.root / "state", max_timeout_fallbacks=2)

        def echo_packet_candidates(_config, packet_path, *_args):
            # Real check-candidates preserves packet order for equal
            # dispatch keys (stable sort); echo the packet back.
            packet = json.loads(Path(packet_path).read_text(encoding="utf-8"))
            return 0, {"candidates": packet["candidates"]}, ""

        with patch.object(state_machine.integrations, "check_candidates", side_effect=echo_packet_candidates), \
             patch.object(state_machine.integrations, "update_readiness") as mock_readiness:
            # 1st timeout: 0-byte hang on opencode-ergo -> skips ahead to different executor (agy-neon-high).
            with patch.object(state_machine, "run_cli", return_value=zero_timeout_res):
                after1 = state_machine._handle_executing(conn, cfg, run, lambda: 2001)
            self.assertEqual(after1["state"], "EXECUTING")
            self.assertEqual(after1["context"]["timeout_fallbacks"], 1)
            self.assertEqual(after1["context"]["active_candidate_idx"], 1)
            self.assertEqual(
                [c["id"] for c in after1["context"]["candidates"]],
                ["opencode-ergo", "agy-neon-high", "opencode-hydrogen-high"],
            )
            self.assertIn("opencode-ergo", after1["context"]["exhausted_workers"])
            mock_readiness.assert_not_called()

            # 2nd timeout: partial output on agy-neon-high -> falls back to remaining opencode-hydrogen-high.
            with patch.object(state_machine, "run_cli", return_value=partial_timeout_res):
                after2 = state_machine._handle_executing(conn, cfg, after1, lambda: 2002)
            self.assertEqual(after2["state"], "EXECUTING")
            self.assertEqual(after2["context"]["timeout_fallbacks"], 2)
            self.assertEqual(after2["context"]["active_candidate_idx"], 2)

            # 3rd timeout: max_timeout_fallbacks=2 exhausted -> BLOCKED.
            with patch.object(state_machine, "run_cli", return_value=partial_timeout_res):
                after3 = state_machine._handle_executing(conn, cfg, after2, lambda: 2003)
            self.assertEqual(after3["state"], "BLOCKED")
            events = conn.execute(
                "SELECT reason FROM transition_events WHERE run_id = ? ORDER BY seq",
                (run["run_id"],),
            ).fetchall()
            reasons = [row["reason"] for row in events[-3:]]
            self.assertEqual(
                reasons,
                [
                    "cli_timeout_zero_output_fallback_from_opencode-ergo",
                    "cli_timeout_fallback_from_agy-neon-high",
                    "cli_timeout_all_candidates_exhausted",
                ],
            )

    def test_verifier_timeout_falls_back_then_blocks_when_exhausted(self):
        cfg = RunnerConfig(state_dir=self.root / "state", max_timeout_fallbacks=1)
        cands = [
            {
                "id": "opencode-ergo",
                "executor": "opencode",
                "model": "amazon-bedrock/global.amazon.ergo-1.0",
                "effort": "default",
                "environment": "local",
                "quota_group": "aws-bedrock",
            },
            {
                "id": "agy-neon-high",
                "executor": "agy",
                "model": "gemini-4-neon-high",
                "effort": "high",
                "environment": "local",
                "quota_group": "google-primary",
            },
        ]
        ctx = {
            "candidates": cands,
            "verification_results": {},
            "blocked_quota_groups": [],
            "disabled_profiles": [],
            "quota_resets": [],
        }
        run = {"run_id": "run-v-to", "current_sha": "c" * 40}
        spec = {"role": "code-reviewer", "read_only": True, "resources": [], "profile": None, "required": True}
        timed_out_res = CliResult(
            status="timed_out",
            exit_code=-9,
            session_id=None,
            structured_output=None,
            stdout_log_path="",
            stderr_log_path="",
            error_detail="cli_timeout_expired",
            retry_after_sec=None,
        )

        # 1st timeout -> alternate verifier exists and budget allows fallback.
        _, needs_retry1 = state_machine._apply_verifier_outcomes(
            cfg, run, ctx, [(spec, cands[0], 1, 3000, 3900, timed_out_res)]
        )
        self.assertTrue(needs_retry1)
        self.assertEqual(ctx["verifier_timeout_fallbacks"], {"code-reviewer": 1})
        self.assertIn("opencode-ergo", ctx["verifier_exclusions"]["code-reviewer"])
        self.assertEqual(state_machine._pick_verifier_candidate(ctx, spec), cands[1])
        other = dict(spec, role="docs-auditor", profile=cands[0]["id"])
        self.assertEqual(state_machine._pick_verifier_candidate(ctx, other), cands[0])
        self.assertNotIn("code-reviewer", ctx["verification_results"])

        # 2nd timeout -> fallback cap reached -> records blocked verifier result instead of looping.
        _, needs_retry2 = state_machine._apply_verifier_outcomes(
            cfg, run, ctx, [(spec, cands[1], 2, 3901, 4801, timed_out_res)]
        )
        self.assertFalse(needs_retry2)
        self.assertEqual(ctx["verification_results"]["code-reviewer"]["verdict"], "blocked")
        self.assertEqual(ctx["verification_results"]["code-reviewer"]["findings"], ["cli_timeout_expired"])


class MergeGateRegressionTests(IsolatedRunnerTestCase):
    """Regressions for PR #14 merge-gate findings (diagnostics, parts, collisions)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _write_events(self, events):
        path = self.root / "stdout.log"
        path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        return path

    def test_parent_startup_error_before_step_start_is_preserved(self):
        from omb_runner.adapters.opencode import read_review_progress
        from omb_runner.opencode_stream import worker_output

        events = [
            {"type": "error", "sessionID": "parent", "message": "429 rate limited"},
            {"type": "step_start", "sessionID": "parent"},
        ]
        path = self._write_events(events)
        self.assertIn("429", read_review_progress(path, final=True).provider_error)
        self.assertIn("429", worker_output(path)[2])

        child_events = [
            {"type": "error", "sessionID": "child", "message": "429 rate limited"},
            {"type": "step_start", "sessionID": "parent"},
        ]
        path = self._write_events(child_events)
        self.assertIsNone(read_review_progress(path, final=True).provider_error)
        # Child 429 is not attributed; the step_start-only stream is
        # nevertheless started-and-unfinished, so worker_output reports
        # it incomplete (without the child's diagnostic text).
        child_failure = worker_output(path)[2]
        self.assertTrue(child_failure)
        self.assertNotIn("429", child_failure)

    def test_lone_startup_error_without_step_start_is_preserved_by_both_paths(self):
        from omb_runner.adapters.opencode import read_review_progress
        from omb_runner.opencode_stream import worker_output

        path = self._write_events([
            {"type": "error", "sessionID": "parent", "message": "429 rate limited"},
        ])
        self.assertIn("429", read_review_progress(path, final=True).provider_error)
        self.assertIn("429", worker_output(path)[2])

    def test_child_error_with_sessionid_alias_is_not_attributed_to_parent(self):
        from omb_runner.adapters.opencode import read_review_progress
        from omb_runner.opencode_stream import worker_output

        path = self._write_events([
            {"type": "step_start", "sessionID": "parent"},
            {"type": "error", "sessionId": "child", "message": "429 rate limited"},
            {"type": "step_finish", "sessionID": "parent", "part": {"messageID": "m", "reason": "stop"}},
        ])
        self.assertIsNone(read_review_progress(path, final=True).provider_error)
        # The bare finish has no parent response, but the child's error
        # cannot be attributed to the parent.
        self.assertNotIn("429", worker_output(path)[2] or "")

    def test_verifier_lone_429_startup_error_classifies_as_quota_not_nonzero(self):
        script = _write_exec_script(
            self.root / "fake-verifier-429",
            """printf '%s\n' '{"type":"error","sessionID":"ses_parent","error":{"message":"429 Too Many Requests"}}'
exit 1""",
        )
        req = CliRequest(
            run_id="r-verifier-429", step_name="code-review-deep.finder1", repo_root=str(self.root),
            executor="opencode", model="opencode/test", effort="default", prompt="review",
            result_kind="verifier", require_final_report=True,
        )
        res = cli_runner.run_cli(req, RunnerConfig(state_dir=self.root / "sv", opencode_bin=str(script)))
        self.assertEqual(res.status, "quota_429")

    def test_single_error_envelope_preserves_provider_diagnostic(self):
        from omb_runner.opencode_stream import worker_output

        path = self.root / "stdout.log"
        path.write_text(json.dumps({"type": "error", "sessionID": "parent", "message": "401 unauthorized"}),
                        encoding="utf-8")
        parent, output, failure = worker_output(path)
        self.assertIsNone(parent)
        self.assertEqual(output, "")
        self.assertIn("401", failure)
        self.assertEqual(worker_output(path, "parent")[:2], ("parent", ""))

    def test_final_text_parts_are_not_merged(self):
        from omb_runner.adapters.opencode import OpencodeAdapter, read_review_progress

        result = {"status": "completed", "changed_files": [], "commit_sha": None,
                  "test_summary": "last part", "remaining_issues": [], "question": None}
        req = CliRequest(run_id="r", step_name="work", repo_root=str(self.root), executor="opencode",
                         model="opencode/test", effort="default", prompt="test")
        stream = "\n".join(json.dumps(e) for e in [
            {"type": "step_start", "sessionID": "parent"},
            {"type": "text", "sessionID": "parent",
             "part": {"id": "p1", "messageID": "m", "text": '{"status": "completed", "test_summary": "trunc'}},
            {"type": "text", "sessionID": "parent",
             "part": {"id": "p2", "messageID": "m", "text": json.dumps(result)}},
        ])
        self.assertIsNone(OpencodeAdapter().parse_output(req, stream, None)[1])
        stop = json.dumps({"type": "step_finish", "sessionID": "parent",
                           "part": {"messageID": "m", "reason": "stop"}})
        stream += "\n" + stop
        self.assertIsNone(OpencodeAdapter().parse_output(req, stream, None)[1])
        lines = [json.loads(line) for line in stream.splitlines()]
        lines[1]["part"]["messageID"] = "draft"
        closed = "\n".join(json.dumps(event) for event in lines)
        self.assertEqual(OpencodeAdapter().parse_output(req, closed, None)[1], result)

        report = {"role": "reviewer", "verdict": "pass", "findings": [], "checked_sha": None,
                  "evidence": [], "unverified_items": [], "next_action": None}
        path = self._write_events([
            {"type": "step_start", "sessionID": "parent"},
            {"type": "text", "sessionID": "parent",
             "part": {"id": "p1", "messageID": "m", "text": json.dumps(report)}},
            {"type": "text", "sessionID": "parent",
             "part": {"id": "p2", "messageID": "m", "text": '{"verdict": "pass", "findings": ['}},
            {"type": "step_finish", "sessionID": "parent", "part": {"messageID": "m", "reason": "stop"}},
        ])
        progress = read_review_progress(path, final=True)
        self.assertFalse(progress.report_is_current)
        self.assertNotEqual(progress.report, report)

    def test_plain_stdout_429_survives_incomplete_log_failure(self):
        script = _write_exec_script(
            self.root / "fake-plain-429",
            """printf '%s\\n' 'Error: HTTP 429 Too Many Requests'
printf '%s\\n' '{"type":"text","sessionID":"parent","part":'
exit 1""",
        )
        req = CliRequest(
            run_id="r-plain", step_name="exec", repo_root=str(self.root), executor="opencode",
            model="amazon-bedrock/global.amazon.ergo-1.0", effort="default", prompt="hello",
            quota_group="aws-bedrock",
        )
        res = cli_runner.run_cli(req, RunnerConfig(state_dir=self.root / "s1", opencode_bin=str(script)))
        self.assertEqual(res.status, "quota_429")

    def test_selector_outputs_protect_configured_db_path_and_sidecars(self):
        run_dir = self.root / "run2"
        run_dir.mkdir()
        db_path = run_dir / "resolved-catalog.json"
        cfg = RunnerConfig(state_dir=self.root / "state-db", db_path=db_path)
        with self.assertRaises(ValueError):
            state_machine._protect_selector_inputs(run_dir, {}, cfg)
        wal = Path(str(run_dir / "planning-catalog.json") + "-wal")
        cfg_retry = RunnerConfig(state_dir=self.root / "state-db2", db_path=wal)
        with self.assertRaises(ValueError):
            state_machine._protect_selector_inputs(run_dir, {}, cfg_retry)

    def test_selector_outputs_protect_results_and_sqlite_sidecars(self):
        run_dir = self.root / "run"
        run_dir.mkdir()
        ctx = {"acceptance_results_path": str(run_dir / "selector-input.json")}
        with self.assertRaises(ValueError):
            state_machine._protect_selector_inputs(run_dir, ctx)
        ctx = {"handoff_path": str(run_dir / "dispatch-candidates.json")}
        with self.assertRaises(ValueError):
            state_machine._protect_selector_inputs(run_dir, ctx)
        ctx = {"selector_results_path": str(run_dir / "resolved-catalog.json")}
        with self.assertRaises(ValueError):
            state_machine._protect_selector_inputs(run_dir, ctx)
        # A SQLite sidecar of a protected input must not be an output either.
        ctx = {"selector_state_path": str(run_dir / "resolved-catalog.json")}
        with self.assertRaises(ValueError):
            state_machine._protect_selector_inputs(run_dir, ctx)
        sidecar_ctx = {"readiness_path": str(run_dir / "planning-catalog.json-wal")}
        with self.assertRaises(ValueError):
            state_machine._protect_selector_inputs(run_dir, sidecar_ctx)
        self.assertFalse((run_dir / "selector-input.json").exists())


if __name__ == "__main__":
    unittest.main()
