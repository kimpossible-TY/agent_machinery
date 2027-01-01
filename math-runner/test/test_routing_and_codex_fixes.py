"""Unit tests for `selector.py` live-selector enrichment/fallback and `CodexAdapter` non-git support."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sqlite3
from contextlib import closing
from unittest import mock
import unittest

from math_runner.adapters.base import CliRequest
from math_runner.adapters.codex import CodexAdapter
from math_runner.cli import main as cli_main
from math_runner.config import MathRunnerConfig
from math_runner.selector import (
    DEFAULT_MATH_PROFILE_ORDER,
    build_math_selector_input,
    resolve_routing_candidates,
)

from helpers import FIXTURES_DIR, cleanup_tree_with_unlink, make_case_dir


def _sample_catalog() -> dict:
    return {
        "version": "test-routing-v1",
        "profiles": [
            {
                "id": "codex-sol",
                "executor": "codex",
                "model": "gpt-6.1-sol",
                "effort": "high",
                "quota_group": "chatgpt-primary",
                "capability_tier": 3,
                "usage_rank": 3,
                "latency_rank": 3,
                "priority": 1,
                "environment": "local",
                "tools": ["repository", "shell"],
                "availability": "available",
            },
            {
                "id": "agy-neon-high",
                "executor": "agy",
                "model": "gemini-4-neon-high",
                "effort": "high",
                "quota_group": "google-primary",
                "capability_tier": 3,
                "usage_rank": 3,
                "latency_rank": 3,
                "priority": 15,
                "environment": "local",
                "tools": ["repository", "shell"],
                "availability": "available",
            },
            {
                "id": "opencode-deepseek",
                "executor": "opencode",
                "model": "opencode/deepseek-v4.1-flash-free",
                "effort": "default",
                "quota_group": "opencode-free",
                "capability_tier": 1,
                "usage_rank": 0,
                "latency_rank": 2,
                "priority": 8,
                "environment": "local",
                "tools": ["repository", "shell"],
                "availability": "available",
            },
        ],
    }


class RoutingAndCodexFixesTests(unittest.TestCase):
    def test_worker_session_and_error_are_bound_to_parent(self):
        import tempfile
        from math_runner.adapters.opencode import OpencodeAdapter, worker_output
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
            self.assertIsNone(OpencodeAdapter().parse_output(resumed, json.dumps(prose), None)[1])
            closed = "\n".join(json.dumps(e) for e in [events[0], prose, finish])
            self.assertEqual(OpencodeAdapter().parse_output(resumed, closed, None)[1], direct)
            chunks = [json.dumps(direct), json.dumps(result)[:20], json.dumps(result)[20:]]
            messages = [dict(type="text", sessionID="parent", part=dict(messageID=str(int(i > 0)), text=t))
                        for i, t in enumerate(chunks)]
            stream = "\n".join(json.dumps(event) for event in [events[0], *messages])
            self.assertIsNone(OpencodeAdapter().parse_output(req, stream, None)[1])
            stop = "\n" + json.dumps(dict(finish, part={"reason": "stop", "messageID": "1"}))
            self.assertEqual(OpencodeAdapter().parse_output(req, stream + stop, None)[1], result)
            same_message = dict(type="text", sessionID="parent", part=dict(messageID="1", text=json.dumps(direct)))
            stream += "\n" + json.dumps(same_message) + stop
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
            from math_runner.opencode_stream import MAX_PARSE_STDOUT_BYTES
            big_chunk = {"type": "text", "sessionID": "parent",
                         "part": {"text": " " * (MAX_PARSE_STDOUT_BYTES // 2 + 1)}}
            path.write_text("\n".join(json.dumps(e) for e in (events[0], big_chunk, big_chunk, events[3], finish)))
            self.assertEqual(worker_output(path)[:2], ("parent", ""))
            for envelope in ({"message": "429"}, {"error": {"message": "429"}}):
                path.write_text(json.dumps(envelope, indent=2))
                self.assertIn("429", worker_output(path, failed=True)[2])

    def test_single_text_envelope_and_startup_diagnostics_are_not_completed(self):
        from math_runner.adapters.opencode import worker_output
        path = self.case_dir / "events"
        path.write_text(json.dumps({
            "type": "text", "sessionID": "parent",
            "part": {"messageID": "m", "text": '{"status": "completed"}'}}))
        parent, output, failure = worker_output(path, "parent")
        self.assertEqual((parent, output), ("parent", ""))
        self.assertTrue(failure)
        events = [{"message": "first no-sid"},
                  {"type": "error", "sessionID": "ses", "error": {"message": "429 second"}}]
        for order in (events, list(reversed(events))):
            path.write_text("".join(json.dumps(e) + "\n" for e in order))
            failure = worker_output(path, failed=True)[2]
            self.assertIn("first no-sid", failure)
            self.assertIn("429 second", failure)
            self.assertLess(failure.index(order[0].get("message", "429 second")),
                            failure.index(order[1].get("message", "429 second")))

    def test_lone_typed_opencode_envelope_is_not_completed(self):
        import tempfile
        from math_runner.adapters.opencode import worker_output
        from math_runner.cli_runner import run_cli
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "events"
            for envelope in (
                {"type": "reasoning", "sessionID": "parent", "text": "thinking"},
                {"type": "patch", "sessionID": "parent", "part": {"text": "{}"}},
                {"type": "synthetic", "sessionID": "parent", "text": "x"},
            ):
                path.write_text(json.dumps(envelope))
                parent, output, failure = worker_output(path, "parent")
                self.assertEqual((parent, output), ("parent", ""))
                self.assertTrue(failure, envelope)
        binary = self.case_dir / "fake-opencode-typed"
        envelope = json.dumps({"type": "reasoning", "sessionID": "parent", "text": "thinking"})
        binary.write_text("#!/bin/sh\nprintf '%s\\n' '" + envelope + "'\n")
        binary.chmod(0o700)
        cfg = MathRunnerConfig(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3", opencode_bin=str(binary))
        result = run_cli(CliRequest(run_id="typed-envelope", step_name="worker", repo_root=str(self.case_dir),
                                    executor="opencode", model="opencode/test", effort="default", prompt="test",
                                    resume_session_id="parent"), cfg)
        self.assertNotEqual(result.status, "ok", result)
        self.assertIsNone(result.structured_output)

    def test_store_reuses_shared_json_text_for_non_utf8_paths(self):
        import os
        from math_runner import catalog_schema, store
        self.assertIs(store.json_text, catalog_schema.json_text)
        bad = os.fsdecode(b"bad-\xff.typ")
        payload = {"path": bad}
        self.assertEqual(json.loads(catalog_schema.json_text(payload)), payload)
        self.assertNotIn(bad, catalog_schema.json_text(payload))

    def test_math_runner_auth_error_uses_lock_committed_readiness_sequence(self):
        import tempfile
        from math_runner.readiness_recovery import note_auth_failure, record_readiness_event, restore_verified_profiles
        from math_runner.readiness_schema import update_readiness
        from math_runner import selector
        with tempfile.TemporaryDirectory() as directory:
            rpath = Path(directory) / "readiness.local.json"
            cfg = MathRunnerConfig(
                state_dir=self.state_dir,
                db_path=self.state_dir / "mr.sqlite3",
                model_selector_root=Path(directory) / "no-selector",
            )
            ctx = {"disabled_profiles": ["p1"]}
            committed = record_readiness_event(
                ctx, selector.update_readiness, cfg,
                readiness_path=str(rpath), event="auth_error", profile_id="p1", now=1000,
            )
            self.assertEqual((committed["applied"], committed["stale"]), (True, False))
            # Operator re-verifies before note_auth_failure runs.
            update_readiness(rpath, event="set-availability", profile_id="p1",
                             availability="available", verified_by="operator", now=1000)
            note_auth_failure(ctx, str(rpath), "p1", 1000, result=committed)
            self.assertEqual(ctx["auth_failed_seq"]["p1"], committed["availability_seq"])
            restore_verified_profiles(ctx, str(rpath), 1000)
            self.assertEqual(ctx["disabled_profiles"], [])
            # Delayed/stale auth_error must not capture the newer verification seq.
            update_readiness(rpath, event="set-availability", profile_id="p1",
                             availability="available", verified_by="operator", now=1200)
            ctx_stale = {"disabled_profiles": ["p1"]}
            stale = record_readiness_event(
                ctx_stale, selector.update_readiness, cfg,
                readiness_path=str(rpath), event="auth_error", profile_id="p1", now=1100,
            )
            self.assertEqual((stale["applied"], stale["stale"]), (False, True))
            note_auth_failure(ctx_stale, str(rpath), "p1", 1100, result=stale)
            self.assertNotIn("p1", ctx_stale.get("auth_failed_seq", {}))
            restore_verified_profiles(ctx_stale, str(rpath), 1200)
            self.assertEqual(ctx_stale["disabled_profiles"], [])

    def test_long_opencode_log_does_not_attribute_child_quota_to_parent(self):
        from math_runner.adapters.opencode import worker_output
        path = self.case_dir / "events"
        events = [{"type": "step_start", "sessionID": "parent"},
                  {"type": "text", "sessionID": "parent", "part": {"text": "x" * 100000}},
                  {"type": "error", "sessionID": "child", "message": "429"},
                  {"type": "step_finish", "sessionID": "parent", "part": {"reason": "stop"}}]
        path.write_text("\n".join(json.dumps(e) for e in events))
        self.assertIsNone(worker_output(path)[2])
        events[2]["sessionID"] = "parent"
        path.write_text("\n".join(json.dumps(e) for e in events))
        self.assertIn("429", worker_output(path)[2])

    def test_exit_zero_opencode_error_does_not_synthesize_completion(self):
        from math_runner.cli_runner import run_cli
        binary = self.case_dir / "fake-opencode"
        cfg = MathRunnerConfig(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3", opencode_bin=str(binary))
        for message, status in (("expired credentials", "auth_error"), ("429 Retry-After: 10", "quota_429"),
                                ("ECONNRESET", "transient_error")):
            error = json.dumps({"error": {"message": message}})
            for redirect in ("", " >&2"):
                binary.write_text(f"#!/bin/sh\necho '{error}'{redirect}\n")
                binary.chmod(0o700)
                result = run_cli(CliRequest(run_id="opencode-error", step_name="worker", repo_root=str(self.case_dir),
                                            executor="opencode", model="opencode/test", effort="default", prompt="test"), cfg)
                self.assertEqual(result.status, status, result)
                self.assertIsNone(result.structured_output)

    def test_opencode_exit_zero_requires_recovery_and_matching_session(self):
        from math_runner.cli_runner import run_cli
        binary = self.case_dir / "fake-opencode"
        cfg = MathRunnerConfig(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3", opencode_bin=str(binary))
        start = dict(type="step_start", sessionID="parent")
        for events, status in (([dict(start, sessionID="child")], "invalid_output"), ([
            start, dict(start, type="retry", message="429 rate limited"),
            dict(start, type="text", part={"messageID": "m", "text": " \t"}),
            dict(start, type="step_finish", part={"messageID": "m", "reason": "stop"}),
        ], "quota_429")):
            lines = " ".join(f"'{json.dumps(event)}'" for event in events)
            binary.write_text(f"#!/bin/sh\nprintf '%s\\n' {lines}\n")
            binary.chmod(0o700)
            result = run_cli(CliRequest(run_id="stream", step_name="worker", repo_root=str(self.case_dir),
                executor="opencode", model="opencode/test", effort="default", prompt="test",
                resume_session_id="parent"), cfg)
            with self.subTest(status=status):
                self.assertEqual(result.status, status, result)
                self.assertIsNone(result.structured_output)

    def test_started_but_unfinished_opencode_stream_is_not_completed(self):
        # BLOCKER regression: step_start-only / tool_use-ending streams with
        # exit 0 must not synthesize ok/completed in Math Runner.
        import sqlite3
        from math_runner.adapters.opencode import worker_output
        from math_runner.cli_runner import run_cli
        from math_runner.selector import build_math_selector_input
        path = self.case_dir / "events"
        start = {"type": "step_start", "sessionID": "parent"}
        tool = {"type": "tool_use", "sessionID": "parent",
                "part": {"messageID": "m1", "tool": "edit"}}
        finish = {"type": "step_finish", "sessionID": "parent",
                  "part": {"messageID": "m1", "reason": "stop"}}
        for events in ([start], [start, tool]):
            path.write_text("\n".join(json.dumps(e) for e in events))
            parent, output, failure = worker_output(path)
            self.assertEqual((parent, output), ("parent", ""))
            self.assertTrue(failure, events)
        # Tool completion alone carries no worker response under the shared protocol.
        path.write_text("\n".join(json.dumps(e) for e in (start, tool, finish)))
        self.assertTrue(worker_output(path)[2])
        # Legacy typeless single-object output keeps its compat path.
        path.write_text(json.dumps({"sessionID": "parent", "part": {"text": "legacy"}}))
        parent, output, failure = worker_output(path, "parent")
        self.assertIsNone(failure)
        self.assertIn("legacy", output)
        # End-to-end: exit 0 with only step_start must not become ok.
        binary = self.case_dir / "fake-opencode-unfinished"
        lines = [json.dumps(start), json.dumps(tool)]
        binary.write_text("#!/bin/sh\nprintf '%s\\n' " + " ".join(f"'{line}'" for line in lines) + "\n")
        binary.chmod(0o700)
        cfg = MathRunnerConfig(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3", opencode_bin=str(binary))
        result = run_cli(CliRequest(run_id="unfinished", step_name="worker", repo_root=str(self.case_dir),
                                    executor="opencode", model="opencode/test", effort="default", prompt="test"), cfg)
        self.assertNotEqual(result.status, "ok", result)
        self.assertIsNone(result.structured_output)
        # Non-UTF-8 file names: task_id must be SQLite-bindable and the
        # selector input JSON must be writable (write_json_atomic path).
        import os
        bad_target = os.fsdecode(b"bad-\xff.typ")
        sel = build_math_selector_input(target_file=bad_target, scope={}, has_authoring_prompt=True)
        sel["task_id"].encode("ascii")
        with sqlite3.connect(":memory:") as db:
            db.execute("INSERT INTO t VALUES (?)", (sel["task_id"],)) if False else None
            db.execute("CREATE TABLE t (task_id TEXT)")
            db.execute("INSERT INTO t VALUES (?)", (sel["task_id"],))
        from math_runner.catalog_schema import write_json_atomic
        import json as _json
        out = self.case_dir / "sel-input.json"
        write_json_atomic(out, sel)
        self.assertEqual(_json.loads(out.read_text(encoding="utf-8")), sel)

    def test_provider_credential_failures_are_auth_errors(self):
        from math_runner.provider_diagnostics import provider_failure
        for diagnostic in ("expired credentials", "credential chain failed", "session has expired"):
            self.assertEqual(provider_failure(diagnostic)[0], "auth_error")

    def test_resume_does_not_reassign_a_replaced_only_route(self):
        from math_runner import state_machine
        path = self.case_dir / "catalog.json"
        sample = _sample_catalog()
        sample["profiles"] = sample["profiles"][:1]
        path.write_text(json.dumps(sample))
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        ctx = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ", scope={},
                                         has_authoring_prompt=False, catalog_path=str(path), now=1000)
        ctx["routing_request"] = {"catalog_path": str(path)}
        ctx["selection_simulated"] = False
        sample["profiles"][0]["model"] = "replacement"
        path.write_text(json.dumps(sample))
        run = {"state": "PAUSED_QUOTA", "context": ctx, "target_file": "main.typ"}
        with mock.patch.object(state_machine.store, "load_run", return_value=run):
            with self.assertRaisesRegex(state_machine.RunnerError, "identity changed"):
                state_machine.resume_run(None, cfg, "paused")

    def test_legacy_decision_cannot_authorize_or_resume_a_worker(self):
        from math_runner import state_machine as sm
        ctx = {"routing_request": {"decision_file": "offline.json"}, "routing_mode": "selector",
               "candidates": [{"id": "fixture"}], "dry_run": True}
        for state, action in (("PAUSED_APPROVAL", sm.approve_run), ("PAUSED_QUOTA", sm.resume_run)):
            run = {"state": state, "run_id": "legacy", "context": ctx}
            with self.subTest(state=state), mock.patch.object(sm.store, "load_run", return_value=run), \
                    mock.patch.object(sm.store, "commit_step") as update, mock.patch.object(sm, "drive") as execute:
                with self.assertRaisesRegex(sm.RunnerError, "simulation_assignment"):
                    action(None, None, "legacy")
                update.assert_not_called()
                execute.assert_not_called()
                self.assertTrue(ctx["dry_run"])

    def test_resume_cannot_mix_saved_decision_with_live_selector(self):
        from math_runner import state_machine
        run = {"state": "PAUSED_QUOTA", "context": {"routing_request": {"decision_file": "fixture.json"}}}
        with mock.patch.object(state_machine.store, "load_run", return_value=run):
            with self.assertRaisesRegex(state_machine.RunnerError, "decision-file"):
                state_machine.resume_run(None, None, "paused", live_selector=True)


    def setUp(self) -> None:
        self.case_dir = make_case_dir("routing-codex")
        self.state_dir = self.case_dir / "state"
        self.run_dir = self.state_dir / "runs" / "r-test"
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.repo_dir = self.case_dir / "non_git_repo"
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        (self.repo_dir / "main.typ").write_text("// Non-git book root\n", encoding="utf-8")

    def tearDown(self) -> None:
        cleanup_tree_with_unlink(self.case_dir)

    def test_build_math_selector_input_enriches_goal_acceptance_and_task_id_digest(self) -> None:
        target = str(self.repo_dir / "chapter 4" / "4.1.typ")
        scope_lines = {
            "mode": "lines",
            "subsection_ids": ["S01", "S02", "S03", "S04"],
            "lines": [86, 250],
            "document_stage": True,
        }
        repair_task = build_math_selector_input(
            target_file=target,
            scope=scope_lines,
            has_authoring_prompt=False,
        )
        self.assertIn(target, repair_task["goal"])
        self.assertIn("mode=lines", repair_task["goal"])
        self.assertIn("S01, S02, S03, S04", repair_task["goal"])
        self.assertIn("lines 86:250", repair_task["goal"])
        self.assertIn("scoped repair", repair_task["goal"])
        self.assertIn("SHA-256", repair_task["goal"])
        self.assertEqual(repair_task["preference"], "quality")
        self.assertEqual(repair_task["environment"], "local")
        self.assertEqual(repair_task["required_tools"], ["repository", "shell"])
        self.assertEqual(repair_task["routing_intent"], "math")

        joined_acc = "\n".join(repair_task["acceptance"])
        for marker in ("SHA-256", "Stage 1", "Stage 2", "Stage 3", "Stage 4", target):
            self.assertIn(marker, joined_acc)

        # Authoring mode produces distinct goal & task_id
        author_task = build_math_selector_input(
            target_file=target,
            scope=scope_lines,
            has_authoring_prompt=True,
        )
        self.assertIn("authoring workflow", author_task["goal"])
        self.assertNotEqual(repair_task["task_id"], author_task["task_id"])

        # Changing blocked_quota_groups or requested_profile updates task_id so model-selector SQLite cache never collides
        blocked_task = build_math_selector_input(
            target_file=target,
            scope=scope_lines,
            has_authoring_prompt=False,
            blocked_quota_groups=["chatgpt-primary"],
        )
        self.assertNotEqual(repair_task["task_id"], blocked_task["task_id"])
        self.assertEqual(blocked_task["blocked_quota_groups"], ["chatgpt-primary"])

        # Deterministic: identical inputs yield identical task_id
        repair_task_again = build_math_selector_input(
            target_file=target,
            scope=scope_lines,
            has_authoring_prompt=False,
        )
        self.assertEqual(repair_task["task_id"], repair_task_again["task_id"])

    def test_local_math_catalog_requires_current_readiness(self):
        path = Path(__file__).resolve().parents[2] / "model-selector/config/catalog.local.json"
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        result = resolve_routing_candidates(
            cfg, run_dir=self.run_dir, target_file="main.typ", scope={}, has_authoring_prompt=False,
            catalog_path=str(path), now=1000,
        )
        self.assertEqual(result.get("error"), "no_available_profiles")

    def test_live_selector_respects_stored_review(self):
        path = self.case_dir / "catalog.json"
        path.write_text(json.dumps(_sample_catalog()))
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        for code in ("stored_assignment_no_longer_available", "stored_assignment_metadata_mismatch"):
            response = {"status": "needs_review", "reason_codes": [code]}
            with mock.patch("math_runner.selector.recommend_model", return_value=(2, response, "")):
                result = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                                    scope={}, has_authoring_prompt=False, catalog_path=str(path),
                                                    live_selector=True, now=1000)
            self.assertEqual(result["status"], "paused_approval")
            self.assertNotIn("candidates", result)

    def test_legacy_sorted_groups_use_readiness(self):
        from math_runner.state_machine import _pick_dispatch_candidate
        path = self.case_dir / "catalog.json"
        path.write_text(json.dumps(_sample_catalog()))
        readiness = self.case_dir / "readiness.json"
        readiness.write_text(json.dumps({"schema_version": 1, "updated_at": 1000, "profiles": {},
                                         "quota_groups": {"chatgpt-primary": {"blocked_until": 1500},
                                                          "google-primary": {"blocked_until": 1200}}}))
        readiness.chmod(0o600)
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        request = {"catalog_path": str(path), "readiness_path": str(readiness)}
        ctx = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ", scope={},
                                         has_authoring_prompt=False, now=1500, **request)
        ctx.update(routing_request=request, blocked_quota_groups=["chatgpt-primary", "google-primary"],
                   quota_resets=[1200, 1500])
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1201)[1]["id"], "agy-neon-high")

    def test_legacy_dispatch_rechecks_expired_group(self):
        from math_runner.state_machine import _pick_dispatch_candidate
        candidate = {"id": "local", "quota_group": "g"}
        ctx = {"candidates": [candidate], "blocked_quota_groups": ["g"], "quota_resets": [1200]}
        self.assertEqual(_pick_dispatch_candidate(None, self.run_dir, ctx, 1100), (None, None))
        self.assertEqual(_pick_dispatch_candidate(None, self.run_dir, ctx, 1201), (0, candidate))

    def test_pin_timeout_is_a_routing_error(self):
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        path = self.case_dir / "catalog.json"
        path.write_text(json.dumps(_sample_catalog()))
        with mock.patch("math_runner.selector.subprocess.run", side_effect=subprocess.TimeoutExpired("selector", 60)):
            result = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ", scope={},
                                                has_authoring_prompt=False, now=1000, catalog_path=str(path),
                                                profile_id="codex-sol")
        self.assertEqual((result["status"], result["exit_code"]), ("error", 124))

    def test_standalone_catalog_schema_matches_selector(self):
        root = Path(__file__).resolve().parents[2]
        for filename in ("catalog_schema.py", "readiness_schema.py", "selection_policy.py", "json_policy.py"):
            source = (root / "model-selector/src/model_selector" / filename).read_bytes()
            for package in ("runner/src/omb_runner", "math-runner/src/math_runner"):
                self.assertEqual((root / package / filename).read_bytes(), source, f"{package}/{filename}")
        for filename in ("process_groups.py", "provider_diagnostics.py", "selector_transport.py", "route_binding.py", "readiness_recovery.py",
                         "opencode_stream.py", "opencode_state.py", "opencode_records.py", "envelope.py", "utf8_safe.py"):
            self.assertEqual((root / "math-runner/src/math_runner" / filename).read_bytes(),
                             (root / "runner/src/omb_runner" / filename).read_bytes())

    def test_direct_profiles_separate_auth_but_share_quota(self):
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        def choose(**options):
            return resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                              scope={}, has_authoring_prompt=False, now=1000,
                                              catalog_path=str(self.case_dir / "missing"), **options)["candidates"][0]
        profiles = [choose(cli="codex"), choose(cli="codex", model="custom"), choose(cli="codex", effort="low")]
        self.assertEqual(len({p["id"] for p in profiles}), 3)
        self.assertEqual({p["quota_group"] for p in profiles}, {"chatgpt-primary"})

    def test_automatic_routing_requires_catalog_and_observes_cooldowns_before_dry_run(self):
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        path = self.case_dir / "worker.json"
        def assign():
            return resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                              scope={}, has_authoring_prompt=False, now=1000,
                                              catalog_path=str(path), runtime_cooldowns={"chatgpt-primary": 1500})
        self.assertEqual(assign(), {"status": "error", "error": f"catalog_not_found:{path}"})
        sample = _sample_catalog()
        sample["profiles"] = sample["profiles"][:1]
        path.write_text(json.dumps(sample))
        result = assign()
        self.assertEqual((result["status"], result["resume_after"]), ("paused_quota", 1500))

    def test_standalone_feedback_persists_between_calls(self):
        from math_runner.selector import update_readiness
        cfg = MathRunnerConfig(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3",
                               model_selector_root=self.case_dir / "absent")
        path = self.case_dir / "feedback.json"
        for event in ("quota_429", "auth_error"):
            rc, _, error = update_readiness(cfg, readiness_path=str(path), event=event,
                                            profile_id="peer", quota_group="shared",
                                            blocked_until=1500, now=1000)
            self.assertEqual(rc, 0, error)
        data = json.loads(path.read_text())
        self.assertEqual(data["quota_groups"]["shared"]["blocked_until"], 1500)
        self.assertEqual(data["profiles"]["peer"]["availability"], "unavailable")

    def test_standalone_catalog_without_selector_rejects_devices(self):
        from math_runner.selector import checked_math_candidates
        cfg = MathRunnerConfig(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3",
                               model_selector_root=self.case_dir / "absent")
        readiness = self.case_dir / "standalone.json"
        readiness.write_text(json.dumps({"schema_version": 1, "updated_at": 1000, "profiles": {}, "quota_groups": {}}))
        readiness.chmod(0o600)
        default = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ", scope={},
                                             has_authoring_prompt=False, readiness_path=str(readiness), now=1000)
        self.assertEqual(default, {"status": "error", "error": "catalog_not_found:None"})
        path = self.case_dir / "catalog.json"
        path.write_text(json.dumps(_sample_catalog()))
        ready = self._verify(_sample_catalog())
        def assign(source):
            return resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                              scope={}, has_authoring_prompt=False, catalog_path=source, readiness_path=ready, now=1000)
        path.write_text(json.dumps(dict(_sample_catalog(), require_verified_math_profiles=True,
                                        routing_preferences=None)))
        candidates = assign(str(path))["candidates"]
        request = {"catalog_path": str(path), "profile_id": "codex-sol", "readiness_path": ready}
        pinned = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ", scope={},
                                             has_authoring_prompt=False, now=1000, **request)
        active, _ = checked_math_candidates(cfg, self.run_dir, request, pinned["candidates"], 1000,
                                            assignment=pinned["dispatch_assignment"])
        self.assertEqual(active[0]["id"], "codex-sol")
        for source, expected in ((str(path), candidates), ("/dev/null", [])):
            self.assertEqual(checked_math_candidates(cfg, self.run_dir, {"catalog_path": source, "readiness_path": ready},
                                                     candidates, 1000), (expected, []))
        self.assertEqual(assign("/dev/null")["status"], "error")
        snapshot = self.run_dir / "normalized-math-catalog.json"
        snapshot.unlink(missing_ok=True)
        path.write_text(json.dumps(_sample_catalog()))
        original = path.read_bytes()
        snapshot.symlink_to(path)
        self.assertEqual(assign(str(path))["status"], "error")
        self.assertEqual(path.read_bytes(), original)
        snapshot.unlink()
        for key in ("availability", "quota_group", "environment", "effort", "priority", "capability_tier"):
            ranked = _sample_catalog()
            ranked["profiles"][0].pop(key)
            path.write_text(json.dumps(ranked))
            self.assertEqual(assign(str(path))["status"], "error", key)
        ranked = _sample_catalog()
        ranked["profiles"][0].pop("tools")
        path.write_text(json.dumps(ranked))
        self.assertEqual(assign(str(path))["status"], "error")
        self.assertEqual(checked_math_candidates(cfg, self.run_dir, {"catalog_path": str(path)},
                                                 candidates, 1000), ([], []))
        path.write_text(json.dumps(dict(_sample_catalog(), require_verified_math_profiles=None)))
        self.assertEqual(assign(str(path))["status"], "error")
        path.write_text(json.dumps(dict(_sample_catalog(), routing_preferences={"math": "bad"})))
        self.assertEqual(assign(str(path))["status"], "error")
        for key in ("capability_tier", "usage_rank", "latency_rank", "priority"):
            sample = _sample_catalog()
            sample["profiles"][0][key] = -1
            path.write_text(json.dumps(sample))
            self.assertEqual(assign(str(path))["status"], "error")
            self.assertEqual(checked_math_candidates(cfg, self.run_dir, {"catalog_path": str(path)},
                                                     candidates, 1000), ([], []))

    def test_dispatch_rechecks_stored_profile_and_shell_access(self):
        from math_runner.state_machine import _pick_dispatch_candidate

        path = self.case_dir / "catalog.json"
        catalog = _sample_catalog()
        catalog["profiles"].append(dict(catalog["profiles"][0], id="paid", fallback_only=True,
                                         tools=["repository"]))
        path.write_text(json.dumps(catalog))
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        result = resolve_routing_candidates(
            cfg, run_dir=self.run_dir, target_file="main.typ", scope={}, has_authoring_prompt=False,
            catalog_path=str(path), now=1000,
        )
        self.assertNotIn("paid", [c["id"] for c in result["candidates"]])
        ctx = {"routing_request": {"catalog_path": str(path)}, "candidates": result["candidates"]}
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1000)[0], 0)
        ctx.update(routing_mode="selector_fallback")
        ctx["routing_request"]["live_selector"] = True
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1000)[0], 0)
        self.assertEqual(ctx["dispatch_assignment"]["standalone_minimum_tier"], 0)
        ctx["question_worker"] = ctx["candidates"][1]["id"]
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1000)[0], 1)
        ctx["question_worker"] = ctx["candidates"][0]["id"]
        catalog["profiles"][0]["availability"] = "unavailable"
        path.write_text(json.dumps(catalog))
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1001)[0], 1)

    def test_dispatch_refreshes_quota_and_accepts_initially_missing_readiness(self):
        from math_runner.state_machine import _pick_dispatch_candidate

        catalog = self.case_dir / "catalog.json"
        readiness = self.case_dir / "readiness.json"
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        request = {"catalog_path": str(catalog), "readiness_path": str(readiness)}
        def assign():
            result = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                                scope={}, has_authoring_prompt=False, now=1000, **request)
            return {"routing_request": request, "candidates": result["candidates"]}
        missing = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                             scope={}, has_authoring_prompt=False, now=1000, **request)
        self.assertEqual(missing, {"status": "error", "error": f"catalog_not_found:{catalog}"})
        sample = _sample_catalog()
        sample["profiles"] = sample["profiles"][:1]
        catalog.write_text(json.dumps(sample))
        ctx = assign()
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1000)[0], 0)
        readiness.write_text(json.dumps({"schema_version": 1, "updated_at": 1000, "profiles": {},
                                         "quota_groups": {"chatgpt-primary": {"blocked_until": 1500}}}))
        readiness.chmod(0o600)
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1100), (None, None))
        self.assertEqual(ctx["quota_resets"], [1500])
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1500)[0], 0)

    def test_profile_cooldown_and_original_selector_floor(self):
        from math_runner.state_machine import _pick_dispatch_candidate

        path = self.case_dir / "catalog.json"
        readiness = self.case_dir / "readiness.json"
        sample = _sample_catalog()
        sample["profiles"] = sample["profiles"][:1]
        path.write_text(json.dumps(sample))
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        request = {"catalog_path": str(path), "readiness_path": str(readiness)}
        readiness.write_text(json.dumps({"schema_version": 1, "updated_at": 1000, "quota_groups": {},
                                         "profiles": {"codex-sol": {"blocked_until": 1500}}}))
        readiness.chmod(0o600)
        def assign(now):
            return resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                              scope={}, has_authoring_prompt=False, now=now, **request)
        self.assertEqual(assign(1100)["resume_after"], 1500)
        snapshot = self.run_dir / "resolved-catalog.json"
        self.assertEqual(json.loads(snapshot.read_text())["profiles"][0]["availability"], "unavailable")
        ctx = {"routing_request": request, "candidates": assign(1501)["candidates"],
               "dispatch_assignment": {"task": {"task_id": "math", "goal": "PDE", "required_tools": ["shell"]},
                                       "assessment": {"minimum_tier": 3}}}
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1501)[0], 0)
        sample["profiles"][0]["capability_tier"] = 2
        path.write_text(json.dumps(sample))
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1501), (None, None))

    def test_explicit_reassignment_drops_session_bound_to_old_route(self):
        from math_runner import state_machine as sm

        old = {"id": "p1", "executor": "codex", "model": "gpt-sol", "effort": "high", "quota_group": "g"}
        reassigned = dict(old, executor="agy", model="gemini-neon")
        ctx = {"candidates": [old], "deferred_candidates": [],
               "resume_sessions": {"p1": "codex-session"}}
        captured = {}

        def fake_commit(conn, run_id, **kwargs):
            captured.update(kwargs)
            return {"context": kwargs.get("context")}

        routing = {"status": "assigned", "routing_mode": "cli",
                   "candidates": [reassigned], "deferred_candidates": [], "candidate_order": ["p1"]}
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        run = {"run_id": "r1", "target_file": str(self.case_dir / "main.typ"),
               "context": {**ctx, "scope": {},
                           "routing_request": {}, "runtime_cooldowns": {}}}
        with mock.patch.object(sm.selector, "resolve_routing_candidates", return_value=routing), \
             mock.patch.object(sm.store, "next_attempt_number", return_value=1), \
             mock.patch.object(sm.store, "commit_step", side_effect=fake_commit):
            sm._handle_scope_validated(None, cfg, run, lambda: 1000)
        self.assertEqual(captured["context"]["resume_sessions"], {})

        # Same route reassignment keeps the session.
        ctx2 = {"candidates": [old], "deferred_candidates": [],
                "resume_sessions": {"p1": "codex-session"}, "scope": {},
                "routing_request": {}, "runtime_cooldowns": {}}
        run2 = {"run_id": "r1", "target_file": str(self.case_dir / "main.typ"), "context": ctx2}
        routing2 = dict(routing, candidates=[dict(old)])
        with mock.patch.object(sm.selector, "resolve_routing_candidates", return_value=routing2), \
             mock.patch.object(sm.store, "next_attempt_number", return_value=1), \
             mock.patch.object(sm.store, "commit_step", side_effect=fake_commit):
            sm._handle_scope_validated(None, cfg, run2, lambda: 1000)
        self.assertEqual(captured["context"]["resume_sessions"], {"p1": "codex-session"})

    def test_reusable_session_requires_matching_bound_route(self):
        from math_runner.state_machine import _reusable_resume_session

        cand = {"id": "p1", "executor": "agy", "model": "gemini-neon", "effort": "high"}
        ctx = {"resume_sessions": {"p1": "codex-session"},
               "resume_session_routes": {"p1": {"executor": "codex", "model": "gpt-sol", "effort": "high"}}}
        self.assertIsNone(_reusable_resume_session(ctx, cand))
        ctx["resume_session_routes"]["p1"] = {"executor": "agy", "model": "gemini-neon", "effort": "high"}
        self.assertEqual(_reusable_resume_session(ctx, cand), "codex-session")

    def test_refresh_protects_legacy_target_and_selector_database(self):
        from math_runner.state_machine import _refresh_default_candidates, RunnerError
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir)
        catalog = self.case_dir / "refresh.json"
        catalog.write_text(json.dumps(_sample_catalog()))
        for name, key in (("normalized-math-catalog.json", "target"), ("resolved-catalog.json", "db")):
            dest = self.run_dir / name
            dest.write_bytes(b"preserve")
            req = {"catalog_path": str(catalog)}
            if key == "db":
                req["selector_state_path"] = str(dest)
            with self.assertRaisesRegex(RunnerError, "selector_input_output_conflict"):
                _refresh_default_candidates(cfg, self.run_dir, {"routing_request": req}, 1000,
                                            target_file=str(dest) if key == "target" else "main.typ")
            self.assertEqual(dest.read_bytes(), b"preserve")
        catalog.unlink()
        catalog.symlink_to(self.case_dir / "missing")
        with self.assertRaisesRegex(ValueError, "invalid_catalog_path"):
            _refresh_default_candidates(cfg, self.run_dir, {"routing_request": req}, 1000)

    def test_resume_refreshes_recovered_default_and_migrates_catalogless_sol(self):
        from math_runner.state_machine import _refresh_default_candidates
        from math_runner.selector import DIRECT_CLI_DEFAULTS
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        path = self.case_dir / "catalog.json"
        ctx = {"routing_request": {"catalog_path": str(path)}, "resume_sessions": {"codex-sol": "old"},
               "candidates": [dict(DIRECT_CLI_DEFAULTS["codex"], id="codex-sol", model="gpt-6.1-sol")]}
        _refresh_default_candidates(cfg, self.run_dir, ctx, 1000)
        self.assertEqual(ctx["candidates"], [DIRECT_CLI_DEFAULTS["codex"]])
        self.assertEqual(ctx["resume_sessions"], {})
        path.write_text(json.dumps(_sample_catalog()))
        readiness = self.case_dir / "readiness.json"
        _refresh_default_candidates(cfg, self.run_dir, ctx, 999)
        ctx["resume_sessions"] = {"codex-sol": "author"}
        ctx["routing_request"]["readiness_path"] = str(readiness)
        readiness.write_text(json.dumps({"schema_version": 1, "updated_at": 1000, "profiles": {},
                                         "quota_groups": {"chatgpt-primary": {"blocked_until": 1500}}}))
        readiness.chmod(0o600)
        _refresh_default_candidates(cfg, self.run_dir, ctx, 1000)
        self.assertNotIn("codex-sol", [c["id"] for c in ctx["candidates"]])
        self.assertEqual(ctx["resume_sessions"], {"codex-sol": "author"})
        from math_runner.state_machine import _pick_dispatch_candidate
        ctx["routing_mode"] = "catalog_default"
        ctx["disabled_profiles"] = [c["id"] for c in ctx["candidates"]]
        self.assertIsNone(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1499)[1])
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1500)[1]["id"], "codex-sol")

        sample = _sample_catalog()
        sample["profiles"] = [dict(sample["profiles"][0], id="replacement")]
        path.write_text(json.dumps(sample))
        _refresh_default_candidates(cfg, self.run_dir, ctx, 1100)
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1100), (None, None))
        self.assertEqual(ctx["quota_resets"], [1500])
        ctx["routing_mode"] = "selector"
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1500), (None, None))

    def test_direct_opencode_uses_provider_quota(self):
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        for model, group in (("openai/gpt-6.2-sol", "openai-api"), ("meta/muse-ember-1.1", "meta-api"),
                             ("opengateway/deepseek/deepseek-v4.1-flash-eco", "opengateway")):
            result = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                                scope={}, has_authoring_prompt=False, now=1000,
                                                cli="opencode", model=model)
            self.assertEqual(result["candidates"][0]["quota_group"], group)

    def test_standalone_pin_retains_original_floor(self):
        from math_runner.selector import checked_math_candidates
        sample = _sample_catalog()
        path = self.case_dir / "catalog.json"
        path.write_text(json.dumps(sample))
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        request = {"catalog_path": str(path), "profile_id": "codex-sol"}
        result = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                            scope={}, has_authoring_prompt=False, now=1000, **request)
        sample["profiles"][0].update(availability="unavailable", capability_tier=2)
        sample["profiles"][1]["capability_tier"] = 2
        path.write_text(json.dumps(sample))
        self.assertEqual(checked_math_candidates(cfg, self.run_dir, request, result["candidates"], 1001,
                                                assignment=result["dispatch_assignment"]), ([], []))

    def test_runtime_cooldown_expires_during_auth_failure(self):
        from math_runner.state_machine import _pick_dispatch_candidate, _record_math_cooldown
        candidates = _sample_catalog()["profiles"][:2]
        ctx = {"candidates": candidates}
        _record_math_cooldown(ctx, candidates[0]["quota_group"], 1100)
        self.assertEqual(_pick_dispatch_candidate(None, None, ctx, 1000)[0], 1)
        ctx["disabled_profiles"] = [candidates[1]["id"]]
        self.assertEqual(_pick_dispatch_candidate(None, None, ctx, 1100)[0], 0)
        self.assertEqual(ctx["quota_resets"], [])

    def test_recovered_default_precedes_paid_and_auth_failure_waits(self):
        from math_runner.state_machine import _pick_dispatch_candidate
        from math_runner.reducer import reduce_repair_outcome
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        path = self.case_dir / "catalog.json"
        sample = _sample_catalog()
        primary = sample["profiles"][0]
        sample["profiles"] = [primary, dict(primary, id="paid", quota_group="api", fallback_only=True)]
        path.write_text(json.dumps(sample))
        ready = self.case_dir / "readiness.json"
        ready.write_text(json.dumps({"schema_version": 1, "updated_at": 1000, "profiles": {},
                                     "quota_groups": {"chatgpt-primary": {"blocked_until": 1500}}}))
        ready.chmod(0o600)
        request = {"catalog_path": str(path), "readiness_path": str(ready)}
        ctx = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                         scope={}, has_authoring_prompt=False, now=1000, **request)
        ctx["routing_request"] = request
        self.assertEqual(ctx["candidates"][0]["id"], "paid")
        ctx["disabled_profiles"] = ["paid"]
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1100), (None, None))
        decision = reduce_repair_outcome(current_state="SCOPED_FIX_LOOP", cli_status="auth_error",
                                         resume_after=min(ctx["quota_resets"]))
        self.assertEqual((decision.next_state, decision.resume_after), ("PAUSED_QUOTA", 1500))
        ctx["disabled_profiles"] = []
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1500)[1]["id"], "codex-sol")
        ctx["disabled_profiles"] = ["codex-sol"]
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1501), (None, None))
        from math_runner.state_machine import _refresh_default_candidates
        ctx["disabled_profiles"] = []
        state = json.loads(ready.read_text())
        state["profiles"]["codex-sol"] = {"availability": "unavailable", "last_error_code": "auth_error"}
        ready.write_text(json.dumps(state))
        for now in (1502, 1503):
            _refresh_default_candidates(cfg, self.run_dir, ctx, now)
            self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, now), (None, None))
        state["profiles"]["codex-sol"] = {"availability": "unknown"}
        ready.write_text(json.dumps(state))
        _refresh_default_candidates(cfg, self.run_dir, ctx, 1503)
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1503), (None, None))
        state["profiles"].clear()
        ready.write_text(json.dumps(state))
        _refresh_default_candidates(cfg, self.run_dir, ctx, 1504)
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1504)[1]["id"], "codex-sol")
        sample["require_verified_math_profiles"] = True
        sample["profiles"][0]["availability"] = "unknown"
        path.write_text(json.dumps(sample))
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1505), (None, None))
        primary.update(availability="available", model="replacement")
        path.write_text(json.dumps(sample))
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1506), (None, None))
        state["profiles"]["codex-sol"] = {"availability": "available", "verified_by": "operator", "verified_at": 1000}
        ready.write_text(json.dumps(state))
        _refresh_default_candidates(cfg, self.run_dir, ctx, 1507)
        self.assertNotIn("codex-sol", [c["id"] for c in ctx["candidates"]])
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1507), (None, None))
        primary.update(model=sample["profiles"][1]["model"], tools=["repository"])
        path.write_text(json.dumps(sample))
        _refresh_default_candidates(cfg, self.run_dir, ctx, 1508)
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1508), (None, None))

    def _verify(self, sample, **timers):
        path = self.case_dir / "readiness.json"
        rows = {p["id"]: {"availability": "available", "verified_by": "operator", "verified_at": 900,
                           **timers.get(p["id"], {})} for p in sample["profiles"]}
        path.write_text(json.dumps({"schema_version": 1, "updated_at": 1000, "profiles": rows, "quota_groups": {}}))
        path.chmod(0o600)
        return str(path)

    def test_deterministic_verified_pin_uses_selector_fallback_policy(self):
        sample = _sample_catalog()
        sample["require_verified_math_profiles"] = True
        sample["profiles"].append(dict(sample["profiles"][0], id="paid", fallback_only=True))
        path = self.case_dir / "catalog.json"
        path.write_text(json.dumps(sample))
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        unverified = resolve_routing_candidates(
            cfg, run_dir=self.run_dir, target_file="main.typ", scope={}, has_authoring_prompt=False,
            now=1000, catalog_path=str(path), profile_id="codex-sol")
        self.assertEqual(unverified["status"], "error")
        ready = self._verify(sample)
        result = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                            scope={}, has_authoring_prompt=False, now=1000,
                                            catalog_path=str(path), profile_id="codex-sol", readiness_path=ready)
        self.assertEqual([c["id"] for c in result["candidates"]], ["codex-sol", "agy-neon-high"])
        self.assertEqual(result["dispatch_assignment"]["assessment"]["minimum_tier"], 3)
        from math_runner.state_machine import _pick_dispatch_candidate
        ctx = {"routing_mode": "profile", "candidates": result["candidates"],
               "routing_request": {"catalog_path": str(path), "readiness_path": ready, "profile_id": "codex-sol"},
               "runtime_cooldowns": {"chatgpt-primary": 1500}}
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1100), (None, None))
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1501)[1]["id"], "codex-sol")
        for strict in (False, True):
            sample["require_verified_math_profiles"] = strict
            path.write_text(json.dumps(sample))
            paused = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                                scope={}, has_authoring_prompt=False, now=1000,
                                                catalog_path=str(path), profile_id="codex-sol",
                                                readiness_path=ready, runtime_cooldowns={"chatgpt-primary": 1500})
            self.assertEqual(paused["resume_after"], 1500, paused)
            snapshot = json.loads((self.run_dir / "resolved-catalog.json").read_text())
            self.assertEqual(snapshot["profiles"][0]["availability"], "unavailable")
            import hashlib
            self.assertEqual(paused["resolved_catalog_sha"], hashlib.sha256(
                (self.run_dir / "resolved-catalog.json").read_bytes()).hexdigest())

    def test_ineligible_cooling_profile_cannot_trigger_quota_wait(self):
        from math_runner.selector import checked_math_candidates
        path = self.case_dir / "catalog.json"
        readiness = self.case_dir / "readiness.json"
        sample = _sample_catalog()
        sample["profiles"] = sample["profiles"][:1]
        sample["require_verified_math_profiles"] = True
        path.write_text(json.dumps(sample))
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        request = {"catalog_path": str(path), "readiness_path": str(readiness)}
        def assign():
            return resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                              scope={}, has_authoring_prompt=False, now=1000, **request)
        sample["profiles"][0]["verified_availability"] = True
        path.write_text(json.dumps(sample))
        self.assertEqual(assign()["status"], "error")
        self._verify(sample)
        candidates = assign()["candidates"]
        tools = sample["profiles"][0].pop("tools")
        path.write_text(json.dumps(sample))
        self.assertEqual(assign()["status"], "error")
        sample["profiles"][0]["tools"] = tools
        path.write_text(json.dumps(sample))
        self._verify(sample, **{"codex-sol": {"blocked_until": 1500}})
        self.assertEqual(assign()["resume_after"], 1500)
        runtime = {"chatgpt-primary": 1200}
        self.assertEqual(checked_math_candidates(cfg, self.run_dir, request, candidates, 1000,
                                                runtime=runtime), ([], [1500]))
        blocked = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ", scope={},
                                              has_authoring_prompt=False, now=1000,
                                              blocked_quota_groups=list(runtime), **request)
        self.assertEqual(blocked["status"], "error")
        sample["profiles"][0]["tools"] = ["repository"]
        path.write_text(json.dumps(sample))
        self.assertEqual(assign()["status"], "error")
        self.assertEqual(checked_math_candidates(cfg, self.run_dir, request, candidates, 1000), ([], []))
        readiness.write_text(json.dumps({"schema_version": 1, "updated_at": 1000, "profiles": {},
                                         "quota_groups": {"chatgpt-primary": 1500}}))
        self.assertEqual(assign()["error"], "invalid_readiness_or_catalog")
        sample["profiles"][0]["tools"] = tools
        path.write_text(json.dumps(sample))
        readiness.unlink()
        readiness.symlink_to(self.case_dir / "missing-readiness")
        self.assertEqual(assign()["error"], "invalid_readiness_or_catalog")
        self.assertEqual(checked_math_candidates(cfg, self.run_dir, request, candidates, 1000), ([], []))
        readiness.unlink()
        self._verify(sample)
        for verified in (True, False):
            sample["require_verified_math_profiles"] = verified
            path.write_text(json.dumps(sample))
            result = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                                scope={}, has_authoring_prompt=False, now=1000,
                                                runtime_cooldowns=runtime, profile_id="codex-sol", **request)
            self.assertEqual(result["resume_after"], 1200, result)

    def test_legacy_pin_keeps_normalized_deferred_peer(self):
        from math_runner.selector import checked_math_candidates
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        path = self.case_dir / "catalog.json"
        profiles = [dict(id="primary", model="first", executor="codex", capability_tier=2),
                    dict(id="peer", model="second", executor="agy", capability_tier=2)]
        path.write_text(json.dumps({"profiles": profiles}))
        request = dict(catalog_path=str(path), profile_id="primary")
        timers = {"agy-default": 1200}
        result = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                            scope={}, has_authoring_prompt=False, now=1000,
                                            runtime_cooldowns=timers, **request)
        self.assertEqual(result["status"], "assigned", result)
        self.assertEqual([p["id"] for p in result["candidates"]], ["primary"])
        self.assertEqual([p["id"] for p in result["deferred_candidates"]], ["peer"])
        self.assertEqual(result["deferred_fallback_resets"], {"peer": 1200})
        candidates = result["candidates"] + result["deferred_candidates"]
        def dispatch(now):
            active, _ = checked_math_candidates(cfg, self.run_dir, request, candidates, now,
                                                assignment=result["dispatch_assignment"], runtime=timers)
            return [p["id"] for p in active]
        self.assertEqual(dispatch(1199), ["primary"])
        self.assertEqual(dispatch(1200), ["primary", "peer"])
        profiles[1]["model"] = "replacement"
        path.write_text(json.dumps({"profiles": profiles}))
        self.assertEqual(dispatch(1201), ["primary"])

    def test_offline_pin_respects_explicit_selector_state(self):
        path = self.case_dir / "catalog.json"
        path.write_text(json.dumps(_sample_catalog()))
        db = self.case_dir / "explicit.sqlite3"
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        result = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                            scope={}, has_authoring_prompt=False, now=1000,
                                            catalog_path=str(path), profile_id="codex-sol",
                                            selector_state_path=str(db))
        self.assertEqual(result["status"], "assigned", result)
        self.assertTrue(db.is_file())
        self.assertFalse((self.run_dir / "pinned-selector.sqlite3").exists())

    def test_live_pinned_math_rechecks_only_assigned_fallbacks(self):
        from math_runner.state_machine import _pick_dispatch_candidate

        path = self.case_dir / "catalog.json"
        readiness = self.case_dir / "readiness.json"
        sample = _sample_catalog()
        path.write_text(json.dumps(sample))
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        request = {"catalog_path": str(path), "readiness_path": str(readiness),
                   "live_selector": True, "profile_id": "codex-sol",
                   "selector_state_path": str(self.case_dir / "pinned.db")}
        result = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                            scope={}, has_authoring_prompt=False, now=1000, **request)
        self.assertEqual([c["id"] for c in result["candidates"]], ["codex-sol", "agy-neon-high"])
        ctx = {"routing_request": request, "candidates": result["candidates"],
               "dispatch_assignment": result["dispatch_assignment"]}
        readiness.write_text(json.dumps({"schema_version": 1, "updated_at": 1000, "quota_groups": {},
                                         "profiles": {"codex-sol": {"availability": "unavailable"}}}))
        readiness.chmod(0o600)
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1001)[0], 1)
        readiness.write_text(json.dumps({"schema_version": 1, "updated_at": 1000, "profiles": {},
                                         "quota_groups": {"chatgpt-primary": {"blocked_until": 1500}}}))
        cooling = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                             scope={}, has_authoring_prompt=False, now=1001, **request)
        self.assertEqual(cooling["resume_after"], 1500)
        readiness.write_text(json.dumps({"schema_version": 1, "updated_at": 1000, "profiles": {},
                                         "quota_groups": {"google-primary": {"blocked_until": 1500}}}))
        reused = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                            scope={}, has_authoring_prompt=False, now=1001, **request)
        fresh = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="different.typ",
                                           scope={}, has_authoring_prompt=False, now=1001, **request)
        self.assertEqual(fresh["deferred_candidates"], reused["deferred_candidates"])
        self.assertEqual(fresh["quota_resets"], [1500])
        reused.update(routing_request=request, disabled_profiles=["codex-sol"])
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, reused, 1001), (None, None))
        self.assertEqual(reused["quota_resets"], [1500])
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, reused, 1500)[1]["id"], "agy-neon-high")
        readiness.write_text(json.dumps({"schema_version": 1, "updated_at": 1000, "profiles": {},
                                         "quota_groups": {"chatgpt-primary": {"blocked_until": 1500}}}))
        sample["profiles"][1]["capability_tier"] = 2
        path.write_text(json.dumps(sample))
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1001), (None, None))

    def test_standalone_unknown_primary_is_excluded(self):
        from math_runner.state_machine import _pick_dispatch_candidate

        path = self.case_dir / "catalog.json"
        sample = _sample_catalog()
        sample["profiles"][0]["availability"] = "unknown"
        path.write_text(json.dumps(sample))
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        result = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                            scope={}, has_authoring_prompt=False,
                                            catalog_path=str(path), now=1000)
        ctx = {"routing_request": {"catalog_path": str(path)}, "candidates": result["candidates"]}
        self.assertNotIn("codex-sol", [candidate["id"] for candidate in result["candidates"]])
        index, selected = _pick_dispatch_candidate(cfg, self.run_dir, ctx, 1000)
        self.assertEqual((index, selected["id"]), (0, "agy-neon-high"))

    def test_legacy_unknown_primary_cooldown_preserves_assigned_api_peer(self):
        from math_runner.state_machine import _pick_dispatch_candidate

        path = self.case_dir / "catalog.json"
        sample = _sample_catalog()
        primary = sample["profiles"][0]
        primary["availability"] = "unknown"
        sample["profiles"] = [primary, dict(primary, id="paid", quota_group="api",
                                            fallback_only=True, availability="available")]
        path.write_text(json.dumps(sample))
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        timers = {primary["quota_group"]: 1200}
        ctx = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ", scope={},
                                         has_authoring_prompt=False, catalog_path=str(path), now=1000,
                                         runtime_cooldowns=timers)
        self.assertEqual(ctx["candidates"][0]["id"], "paid")
        ctx.update(routing_request={"catalog_path": str(path)}, runtime_cooldowns=timers)
        self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1000)[1]["id"], "paid")

    def test_partial_legacy_profiles_are_rechecked_against_current_catalog(self):
        from math_runner.state_machine import _pick_dispatch_candidate

        path = self.case_dir / "partial-catalog.json"
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        for tier in ({}, {"capability_tier": 3}, {"tools": ["repository", "shell"]}):
            profile = dict(id="legacy", model="test", executor="codex", **tier)
            path.write_text(json.dumps({"profiles": [profile]}))
            result = resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                                scope={}, has_authoring_prompt=False,
                                                catalog_path=str(path), now=1000)
            ctx = {"routing_request": {"catalog_path": str(path)}, "candidates": result["candidates"]}
            self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1000)[0], 0)
            for change in ({"model": "other"}, {"tools": ["repository"]}, {"availability": "unavailable"}):
                path.write_text(json.dumps({"profiles": [dict(profile, **change)]}))
                self.assertEqual(_pick_dispatch_candidate(cfg, self.run_dir, ctx, 1001), (None, None))

    def test_empty_and_legacy_catalogs(self):
        path = self.case_dir / "legacy.json"
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        def resolve(catalog):
            path.write_text(json.dumps(catalog))
            return resolve_routing_candidates(cfg, run_dir=self.run_dir, target_file="main.typ",
                                              scope={}, has_authoring_prompt=False,
                                              catalog_path=str(path), now=1000)
        self.assertEqual(resolve({"profiles": [], "require_verified_math_profiles": True})["status"], "error")
        sample = _sample_catalog()["profiles"][0]
        for tools in (None, {"repository": False, "shell": False}, ["shell", "repository", {}]):
            self.assertEqual(resolve({"profiles": [dict(sample, tools=tools)]})["status"], "error")
        legacy = {"profiles": [dict(sample, id=pid) for pid in ("opencode-deepseek", "agy-hydrogen-high")]}
        self.assertEqual(resolve(legacy)["candidates"][0]["id"], "agy-hydrogen-high")

    def test_math_selector_records_the_sqlite_assignment_key_for_escaped_filenames(self):
        path = self.case_dir / "catalog.json"
        path.write_text(json.dumps(_sample_catalog()))
        state = self.case_dir / "selector.sqlite3"
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        for target in ("chapter\\notes.typ", os.fsdecode(b"chapter-\xff.typ")):
            task = build_math_selector_input(target_file=target, scope={}, has_authoring_prompt=False,
                                             requested_profile="codex-sol")
            result = resolve_routing_candidates(
                cfg, run_dir=self.run_dir, target_file=target, scope={}, has_authoring_prompt=False,
                catalog_path=str(path), profile_id="codex-sol", selector_state_path=str(state), now=1000,
            )
            self.assertEqual(result["status"], "assigned", result)
            key = result["selector_task_id"]
            self.assertEqual(key, task["task_id"])
            self.assertEqual(key, result["dispatch_assignment"]["task"]["task_id"])
            self.assertEqual(key, result["selector_raw"]["task_id"])
            from math_runner.catalog_schema import ESCAPED_STORAGE_PREFIX
            storage_key = ESCAPED_STORAGE_PREFIX + key
            with closing(sqlite3.connect(state)) as conn:
                self.assertEqual(conn.execute("SELECT task_id FROM assignments WHERE task_id=?", (storage_key,)).fetchone(),
                                 (storage_key,))
                self.assertIsNone(conn.execute("SELECT task_id FROM assignments WHERE task_id=?", (key,)).fetchone())

    def test_pinned_paid_profile_requires_verified_availability(self):
        path = self.case_dir / "catalog.json"
        catalog = _sample_catalog()
        catalog["profiles"].append(dict(catalog["profiles"][0], id="paid", fallback_only=True,
                                        availability="unknown"))
        path.write_text(json.dumps(catalog))
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        result = resolve_routing_candidates(
            cfg, run_dir=self.run_dir, target_file="main.typ", scope={}, has_authoring_prompt=False,
            catalog_path=str(path), profile_id="paid", now=1000,
        )
        self.assertEqual(result.get("error"), "profile_not_verified:paid")

    def test_math_order_uses_catalog_and_keeps_paid_fallback_last(self):
        cat_path = self.case_dir / "math-catalog.json"
        catalog = _sample_catalog()
        catalog["profiles"].append(dict(catalog["profiles"][0], id="paid", fallback_only=True))
        catalog["routing_preferences"] = {"math": ["paid", "agy-neon-high", "codex-sol"]}
        cat_path.write_text(json.dumps(catalog))
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        result = resolve_routing_candidates(
            cfg, run_dir=self.run_dir, target_file="main.typ", scope={}, has_authoring_prompt=False,
            catalog_path=str(cat_path), now=1000,
        )
        self.assertEqual([c["id"] for c in result["candidates"]],
                         ["agy-neon-high", "codex-sol", "opencode-deepseek", "paid"])

    def test_selector_error_does_not_reparse_invalid_catalog(self):
        cat_path = self.case_dir / "catalog.json"
        cat_path.write_text("{}")
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        with mock.patch("math_runner.selector.recommend_model", return_value=(2, {"status": "error"}, "")):
            result = resolve_routing_candidates(
                cfg, run_dir=self.run_dir, target_file="main.typ", scope={}, has_authoring_prompt=False,
                catalog_path=str(cat_path), now=1000, live_selector=True)
        self.assertEqual(result["status"], "error")

    def test_live_selector_defense_in_depth_falls_back_to_catalog_chain_instead_of_stranding(self) -> None:
        cat_path = self.case_dir / "catalog.json"
        cat_path.write_text(json.dumps(_sample_catalog()), encoding="utf-8")
        readiness_path = self.case_dir / "readiness.json"
        readiness_path.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "updated_at": 1_700_000_000,
                    "profiles": {},
                    "quota_groups": {
                        "chatgpt-primary": {"blocked_until": 1_700_000_600, "reason": "quota_429"},
                    },
                }
            ),
            encoding="utf-8",
        )
        readiness_path.chmod(0o600)
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        readiness_path.chmod(0o600)
        scope = {"mode": "lines", "subsection_ids": ["S01"], "lines": [86, 96], "document_stage": False}
        fake_sel_out = {
            "task_id": "math-runner:4.1:test",
            "status": "needs_clarification",
            "reason_codes": ["spec_not_sufficiently_clear"],
        }

        with mock.patch("math_runner.selector.recommend_model", return_value=(2, fake_sel_out, "")):
            routing = resolve_routing_candidates(
                cfg,
                run_dir=self.run_dir,
                target_file=str(self.repo_dir / "4.1.typ"),
                scope=scope,
                has_authoring_prompt=False,
                catalog_path=str(cat_path),
                readiness_path=str(readiness_path),
                selector_state_path=str(self.case_dir / "sel.sqlite3"),
                live_selector=True,
                now=1_700_000_100,
            )

        self.assertEqual(routing["status"], "assigned")
        self.assertEqual(routing["routing_mode"], "selector_fallback")
        self.assertEqual(routing["selector_fallback_reason"], "needs_clarification")
        self.assertEqual(routing["selector_raw"], fake_sel_out)
        # chatgpt-primary is cooling down at now=1_700_000_100, so agy-neon-high leads, followed by opencode-deepseek
        self.assertEqual([c["id"] for c in routing["candidates"]], ["agy-neon-high", "opencode-deepseek"])
        self.assertEqual(DEFAULT_MATH_PROFILE_ORDER[0], "codex-sol")

    def test_cli_dry_run_with_live_selector_fallback_reaches_dry_run_ready_with_active_candidate(self) -> None:
        target = self.repo_dir / "4.1.typ"
        target.write_text((FIXTURES_DIR / "completeness_defect.typ").read_text(encoding="utf-8"), encoding="utf-8")
        cat_path = self.case_dir / "catalog.json"
        cat_path.write_text(json.dumps(_sample_catalog()), encoding="utf-8")

        fake_sel_out = {
            "task_id": "math-runner:4.1:test",
            "status": "needs_review",
            "reason_codes": ["low_confidence_binary"],
        }
        env = {
            **os.environ,
            "MATH_RUNNER_STATE_DIR": str(self.state_dir),
            "MATH_RUNNER_DB": str(self.state_dir / "mr.sqlite3"),
            "MATH_RUNNER_DEFAULT_READINESS": str(self.case_dir / "no_readiness.json"),
        }
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch("math_runner.selector.recommend_model", return_value=(2, fake_sel_out, "")),
            mock.patch("sys.stdout", out_buf),
            mock.patch("sys.stderr", err_buf),
        ):
            rc = cli_main(
                [
                    "run",
                    str(target),
                    "--subsection",
                    "S01",
                    "--repo-root",
                    str(self.repo_dir),
                    "--catalog",
                    str(cat_path),
                    "--live-selector",
                    "--dry-run",
                    "--json",
                ]
            )

        self.assertEqual(rc, 11, err_buf.getvalue())
        summary = json.loads(out_buf.getvalue())
        self.assertEqual(summary["state"], "PAUSED_APPROVAL")
        self.assertEqual(summary["pause_reason"], "dry_run_ready")
        self.assertIsNotNone(summary["routing"]["active_candidate"])
        self.assertEqual(summary["routing"]["active_candidate"]["id"], "codex-sol")

    def test_decision_input_is_protected_before_snapshot_write(self):
        from math_runner.selector import resolve_routing_candidates
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        for name in ("resolved-catalog.pool.json", "selector-resolved-catalog.json", "resolved-catalog.json", "selector-input.json"):
            path = self.case_dir / name
            path.write_text("original")
            response = resolve_routing_candidates(cfg, run_dir=self.case_dir, target_file="doc.typ",
                scope={}, has_authoring_prompt=False, decision_file=str(path), now=1)
            self.assertEqual(response["error"], "selector_input_output_conflict")
            self.assertEqual(path.read_text(), "original")

    def test_offline_decision_file_preserves_paused_approval_and_populates_question(self) -> None:
        cat_path = self.case_dir / "catalog.json"
        cat_path.write_text(json.dumps(_sample_catalog()), encoding="utf-8")
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")

        # 1) Ambiguous spec without clarification_question -> paused_approval (needs_review in policy v3) with reason_codes in question
        uncertain_decision = self.case_dir / "uncertain_decision.json"
        uncertain_decision.write_text(
            json.dumps(
                {
                    "answers": {
                        "spec_sufficient": {"type": "noul", "noul": 0.25, "confidence": 0.95},
                        "needs_visual": {"type": "noul", "noul": 0.02, "confidence": 0.95},
                        "complexity": {
                            "type": "score",
                            "score": 1.0,
                            "probabilities": {"0": 0.0, "1": 1.0, "2": 0.0, "3": 0.0},
                            "confidence": 0.95,
                        },
                        "impact": {
                            "type": "score",
                            "score": 1.0,
                            "probabilities": {"0": 0.0, "1": 1.0, "2": 0.0, "3": 0.0},
                            "confidence": 0.95,
                        },
                    }
                }
            ),
            encoding="utf-8",
        )
        routing_rev = resolve_routing_candidates(
            cfg,
            run_dir=self.run_dir,
            target_file=str(self.repo_dir / "4.1.typ"),
            scope={"mode": "subsection", "subsection_ids": ["S01"], "lines": None, "document_stage": False},
            has_authoring_prompt=False,
            catalog_path=str(cat_path),
            selector_state_path=str(self.case_dir / "sel_offline_1.sqlite3"),
            decision_file=str(uncertain_decision),
            live_selector=False,
            now=1_700_000_000,
        )
        self.assertEqual(routing_rev["status"], "paused_approval")
        self.assertIn(routing_rev["pause_reason"], ("needs_review", "needs_clarification"))
        self.assertIsInstance(routing_rev.get("question"), str)
        self.assertTrue(
            "spec_sufficiency_uncertain" in routing_rev["question"]
            or "spec_not_sufficiently_clear" in routing_rev["question"]
        )

        # 2) Policy v3 clarification decision (`noul <= 0.20` + triggered clarification question) -> needs_clarification + exact clarification_question
        clarify_decision = self.case_dir / "clarify_decision.json"
        clarify_decision.write_text(
            json.dumps(
                {
                    "answers": {
                        "spec_sufficient": {"type": "noul", "noul": 0.10, "confidence": 0.95},
                        "missing_handoff_contents": {"type": "noul", "noul": 0.95, "confidence": 0.95},
                        "needs_visual": {"type": "noul", "noul": 0.02, "confidence": 0.95},
                        "complexity": {
                            "type": "score",
                            "score": 1.0,
                            "probabilities": {"0": 0.0, "1": 1.0, "2": 0.0, "3": 0.0},
                            "confidence": 0.95,
                        },
                        "impact": {
                            "type": "score",
                            "score": 1.0,
                            "probabilities": {"0": 0.0, "1": 1.0, "2": 0.0, "3": 0.0},
                            "confidence": 0.95,
                        },
                    }
                }
            ),
            encoding="utf-8",
        )
        routing_clar = resolve_routing_candidates(
            cfg,
            run_dir=self.run_dir,
            target_file=str(self.repo_dir / "4.1.typ"),
            scope={"mode": "subsection", "subsection_ids": ["S01"], "lines": None, "document_stage": False},
            has_authoring_prompt=False,
            catalog_path=str(cat_path),
            selector_state_path=str(self.case_dir / "sel_offline_2.sqlite3"),
            decision_file=str(clarify_decision),
            live_selector=False,
            now=1_700_000_000,
        )
        self.assertEqual(routing_clar["status"], "paused_approval")
        self.assertEqual(routing_clar["pause_reason"], "needs_clarification")
        self.assertEqual(
            routing_clar["question"],
            "What must the prerequisite handoff contain before implementation can start?",
        )

        # 3) Explicit `question` field in selector_raw takes precedence over clarification_question / reason_codes
        custom_sel_out = {
            "status": "needs_clarification",
            "question": "Specify boundary regularity assumption on Omega.",
            "clarification_question": "Fallback clarification question.",
            "reason_codes": ["spec_not_sufficiently_clear"],
        }
        with mock.patch("math_runner.selector.recommend_model", return_value=(2, custom_sel_out, "")):
            routing_q = resolve_routing_candidates(
                cfg,
                run_dir=self.run_dir,
                target_file=str(self.repo_dir / "4.1.typ"),
                scope={"mode": "subsection", "subsection_ids": ["S01"], "lines": None, "document_stage": False},
                has_authoring_prompt=False,
                catalog_path=str(cat_path),
                decision_file=str(clarify_decision),
                live_selector=False,
                now=1_700_000_000,
            )
        self.assertEqual(routing_q["status"], "paused_approval")
        self.assertEqual(routing_q["question"], "Specify boundary regularity assumption on Omega.")

    def test_codex_adapter_includes_skip_git_repo_check_for_exec_and_resume(self) -> None:
        adapter = CodexAdapter()
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        last_msg = str(self.case_dir / "last_msg.json")
        schema_path = str(cfg.worker_schema_path)

        fresh_req = CliRequest(
            run_id="r-1",
            step_name="scoped_fix:S01",
            repo_root=str(self.repo_dir),
            executor="codex",
            model="gpt-6.1-sol",
            effort="high",
            prompt="Fix defects.",
            output_schema_path=schema_path,
            read_only=True,
        )
        fresh_cmd = adapter.build_command(fresh_req, cfg, last_msg)
        self.assertEqual(fresh_cmd.argv[:3], [cfg.codex_bin, "exec", "--skip-git-repo-check"])
        self.assertNotIn("resume", fresh_cmd.argv[:4])
        self.assertIn("-C", fresh_cmd.argv)
        self.assertEqual(fresh_cmd.argv[fresh_cmd.argv.index("-C") + 1], str(self.repo_dir))
        self.assertIn("--json", fresh_cmd.argv)
        self.assertIn('sandbox_mode="read-only"', fresh_cmd.argv)
        self.assertEqual(fresh_cmd.argv[fresh_cmd.argv.index("--output-schema") + 1], schema_path)
        self.assertEqual(fresh_cmd.argv[-3:], ["-o", last_msg, "-"])
        self.assertEqual(fresh_cmd.cwd, str(self.repo_dir))

        resume_req = CliRequest(
            run_id="r-1",
            step_name="authoring",
            repo_root=str(self.repo_dir),
            executor="codex",
            model="gpt-6.1-sol",
            effort="high",
            prompt="Continue authoring.",
            resume_session_id="00000000-0000-0000-0000-000000000001",
            output_schema_path=schema_path,
        )
        resume_cmd = adapter.build_command(resume_req, cfg, last_msg)
        self.assertEqual(
            resume_cmd.argv[:5],
            [
                cfg.codex_bin,
                "exec",
                "resume",
                "--skip-git-repo-check",
                "00000000-0000-0000-0000-000000000001",
            ],
        )
        self.assertIn("resume", resume_cmd.argv[1:4])
        self.assertEqual(resume_cmd.argv[-3:], ["-o", last_msg, "-"])

    @unittest.skipUnless(os.environ.get("MATH_RUNNER_TEST_CODEX_PROBE") == "1",
                         "requires explicit opt-in to run the local Codex CLI")
    def test_opt_in_codex_reaches_missing_schema_in_non_git_directory(self):
        cfg = MathRunnerConfig.from_env(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3")
        missing_schema = self.case_dir / "missing_schema.json"
        self.assertFalse(missing_schema.exists())
        req = CliRequest(
            run_id="r-probe", step_name="probe", repo_root=str(self.repo_dir),
            executor="codex", model="gpt-6.1-sol", effort="high", prompt="noop",
            output_schema_path=str(missing_schema), read_only=True,
        )
        cmd = CodexAdapter().build_command(req, cfg, str(self.case_dir / "last_msg.json"))
        self.assertEqual(cmd.argv[cmd.argv.index("--output-schema") + 1], str(missing_schema))
        env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(self.case_dir)}
        proc = subprocess.run(cmd.argv, cwd=cmd.cwd, env=env, input="noop", capture_output=True,
                              text=True, timeout=15, check=False)
        message = f"{proc.stdout}\n{proc.stderr}".lower()
        self.assertIn(proc.returncode, (1, 2))
        self.assertNotIn("not inside a trusted directory", message)
        self.assertRegex(message, r"missing_schema\.json|(?:read|open|load) (?:the )?output[- ]schema")
        self.assertRegex(message, r"no such file|file not found|os error 2|cannot find the file")


class MergeGateRegressionTests(unittest.TestCase):
    """Regressions for PR #14 merge-gate findings in the math adapter/selector."""

    def setUp(self):
        self.case_dir = make_case_dir("math-merge-gate-")
        self.addCleanup(cleanup_tree_with_unlink, self.case_dir)
        self.run_dir = self.case_dir / "run"
        self.run_dir.mkdir(parents=True)
        self.state_dir = self.case_dir / "state"
        self.state_dir.mkdir()

    def _write_events(self, events):
        path = self.case_dir / "stdout.log"
        path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
        return path

    def test_parent_startup_error_before_step_start_is_preserved(self):
        from math_runner.adapters.opencode import worker_output

        path = self._write_events([
            {"type": "error", "sessionID": "parent", "message": "429 rate limited"},
            {"type": "step_start", "sessionID": "parent"},
        ])
        self.assertIn("429", worker_output(path)[2])

        path = self._write_events([
            {"type": "error", "sessionID": "child", "message": "429 rate limited"},
            {"type": "step_start", "sessionID": "parent"},
        ])
        # The child's 429 is not attributed to the parent, but a stream
        # ending right after step_start is started-and-unfinished, so it
        # is reported incomplete rather than a clean empty result.
        child_failure = worker_output(path)[2]
        self.assertTrue(child_failure)
        self.assertNotIn("429", child_failure)

        path = self.case_dir / "stdout.log"
        path.write_text(json.dumps({"type": "error", "sessionID": "parent", "message": "401 unauthorized"}),
                        encoding="utf-8")
        parent, output, failure = worker_output(path)
        # A standalone error may be diagnosed but cannot authorize a new session.
        self.assertEqual((parent, output), (None, ""))
        self.assertIn("401", failure)
        self.assertEqual(worker_output(path, "parent")[:2], ("parent", ""))

    def test_final_text_parts_are_not_merged(self):
        from math_runner.adapters.opencode import OpencodeAdapter

        result = {"status": "completed", "changed_files": [], "summary": "last part",
                  "remaining_issues": [], "question": None}
        req = CliRequest(run_id="r", step_name="work", repo_root=str(self.case_dir),
                         executor="opencode", model="opencode/test", effort="default", prompt="test")
        stream = "\n".join(json.dumps(e) for e in [
            {"type": "step_start", "sessionID": "parent"},
            {"type": "text", "sessionID": "parent",
             "part": {"id": "p1", "messageID": "m", "text": '{"status": "completed", "summary": "trunc'}},
            {"type": "text", "sessionID": "parent",
             "part": {"id": "p2", "messageID": "m", "text": json.dumps(result)}},
        ])
        self.assertIsNone(OpencodeAdapter().parse_output(req, stream, None)[1])
        stream += "\n" + json.dumps({"type": "step_finish", "sessionID": "parent",
                                      "part": {"messageID": "m", "reason": "stop"}})
        # A malformed fragment within a single message vetoes completion, even
        # when followed by a well-formed part. A new message supersedes it.
        self.assertIsNone(OpencodeAdapter().parse_output(req, stream, None)[1])
        records = [json.loads(line) for line in stream.splitlines()]
        records[1]["part"]["messageID"] = "draft"
        closed = "\n".join(json.dumps(e) for e in records)
        self.assertEqual(OpencodeAdapter().parse_output(req, closed, None)[1], result)

    def test_checked_candidates_reject_default_selector_state_collision(self):
        from math_runner.selector import _protect_dispatch_inputs, checked_math_candidates

        from dataclasses import replace

        cfg = MathRunnerConfig(state_dir=self.state_dir, db_path=self.state_dir / "mr.sqlite3",
                               model_selector_root=self.case_dir / "absent")
        catalog = self.case_dir / "catalog.json"
        catalog.write_text(json.dumps(_sample_catalog()))
        candidates = resolve_routing_candidates(
            cfg, run_dir=self.run_dir, target_file="main.typ", scope={}, has_authoring_prompt=False,
            catalog_path=str(catalog), now=1000,
        )["candidates"]
        # Reassignment must also protect the default selector DB path, which
        # is used when the stored request has no explicit selector state.
        cfg = replace(cfg, default_selector_state=self.run_dir / "dispatch-catalog.json")
        # The default selector DB path itself is a checked output collision.
        self.assertEqual(
            checked_math_candidates(cfg, self.run_dir, {"catalog_path": str(catalog)}, candidates, 1000),
            ([], []),
        )
        with self.assertRaises(ValueError):
            _protect_dispatch_inputs(self.run_dir, str(self.run_dir / "math-check-candidates.json"))
        with self.assertRaises(ValueError):
            _protect_dispatch_inputs(self.run_dir, str(self.run_dir / "resolved-catalog.json-wal"))
        # Reassignment receives the real target document, not a placeholder.
        from math_runner.state_machine import _pick_dispatch_candidate

        ctx = {"routing_request": {"catalog_path": str(catalog)}, "candidates": candidates}
        target = self.run_dir / "dispatch-catalog.json"
        idx, _cand = _pick_dispatch_candidate(cfg, self.run_dir, ctx, 1000, target_file=str(target))
        self.assertIsNone(idx)


if __name__ == "__main__":
    unittest.main()
