"""Isolated SQL, CLI, model accounting and privacy contracts for Phase 1."""
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from unittest.mock import patch

from runner_test_case import IsolatedRunnerTestCase

from omb_runner import harness_capture as capture, harness_data, store, work_items
from omb_runner.adapters import CliRequest
from omb_runner.cli_runner import run_cli
from omb_runner.config import RunnerConfig

SCHEMA = Path(capture.__file__).parent / "schemas/harness-event-v1.schema.json"
A, B = "a" * 40, "b" * 40
SECRET = "private-DO-NOT-COPY"


class CaptureTest(IsolatedRunnerTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "store #1.sqlite3"
        self.conn = store.connect(self.db)
        self.addCleanup(self.conn.close)
        self.ctx = {
            "human_note": SECRET,
            "task_snapshot": {"goal": SECRET, "acceptance": [SECRET]},
            "selector_input": {"routing_intent": "coding", "goal": SECRET},
            "verification_policy": {"version": 1, "notes": SECRET},
            "verification_specs": [{"role": "tester", "strategy": "code-test-isolated", "private": SECRET}],
            "verification_plan": {"stage": "slice", "changed_paths": [SECRET]},
        }

    def start(self, run="r", **kwargs):
        return store.create_run(self.conn, run_id=run, repo_root=str(self.root),
                                task_id="task", plan_id="plan", base_sha=A, context=self.ctx, now=1, **kwargs)

    def step(self, state, **kwargs):
        return store.commit_step(self.conn, "r", next_state=state, context=self.ctx, now=2,
                                 reason=kwargs.pop("reason", SECRET), **kwargs)

    def cli(self, *args, code=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            actual = harness_data.main(["--db", str(self.db), *args])
        self.assertEqual(actual, code, err.getvalue())
        self.assertNotIn(SECRET, out.getvalue() + err.getvalue())
        self.assertNotIn(str(self.root), out.getvalue())
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def assert_contract(self, events):
        # The core suite has zero dependencies. Also validate the complete JSON
        # Schema when run in the documented optional jsonschema environment.
        schema = json.loads(SCHEMA.read_text())
        for e in events:
            self.assertEqual(set(schema["required"]), set(e))
            branch = next(s["properties"] for s in schema["oneOf"]
                          if e["kind"] in s["properties"]["kind"].get("enum", [s["properties"]["kind"].get("const")]))
            definition = branch["data"]["$ref"].split("/")[-1]
            self.assertEqual(set(schema["$defs"][definition]["required"]), set(e["data"]))
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            return
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        for e in events:
            validator.validate(e)

    def test_selection_parallel_attempts_checks_and_redaction(self):
        with patch.dict(os.environ, HARNESS_EXPERIMENT_ID="experiment", HARNESS_VARIANT="B", HARNESS_CASE_ID="42"):
            self.start()
        self.step("PLAN_VALIDATED")
        self.ctx.update(candidates=[{"id": "eco"}, {"id": "top"}],
                        assessment={"routing_intent": "coding", "impact_tier": 3, "complexity_tier": 2})
        self.step("MODEL_SELECTED", resolved_catalog_sha="f"*64, selector_task_id="sel",
                  attempt_record=store.AttemptRecord("model_select", 1, "ok", 2, 2,
                      profile_id="eco", result_json={"policy_version": "4", "simulation": False, "raw": SECRET}))
        self.step("VERIFYING")
        records = []
        for i, verdict in enumerate(("pass", "fail")):
            result = dict(verdict=verdict, checked_sha=A, findings=[SECRET], unverified_items=[SECRET] if i == 0 else [])
            records.append(store.AttemptRecord(f"verify:tester:finder{i+1}", 1, "ok", 2, 4,
                model="provider/vendor/model", profile_id="top", executor="opencode", cli_session_id=SECRET,
                stdout_log_path=SECRET, stderr_log_path=SECRET, exit_code=0, result_json=result))
        self.ctx["verification_results"] = {"tester": records[0].result_json}
        self.step("GATING", attempt_records=records)
        self.ctx["gate_summary"] = {"checks": {"repo_status": {"dirty": True}}}
        self.step("BLOCKED", attempt_record=store.AttemptRecord("gate", 1, "failed", 4, 5,
                  result_json={"passed": False, "failures": [{"gate": "verifying", "detail": SECRET}]}))
        events = self.cli("export")
        self.assert_contract(events)
        self.assertEqual([e["transition_seq"] for e in events], list(range(6)))
        created = events[0]["data"]
        self.assertEqual((created["experiment_id"], created["variant"], created["case_id"]), ("experiment", "B", "42"))
        self.assertEqual(created["harness"]["stage"], "slice")
        self.assertRegex(created["harness"]["code_sha256"], "^[a-f0-9]{64}$")
        self.assertEqual(events[2]["data"]["selector_policy"], "4")
        self.assertFalse(events[2]["data"]["simulation"])
        self.assertEqual(events[2]["data"]["candidate_order"], ["eco", "top"])
        self.assertEqual(events[-2]["data"]["checks"][0]["verdict"], "unverified")
        self.assertEqual([a["id"] for a in events[-2]["data"]["attempts"]], [2, 3])
        self.assertEqual([a["reported_verdict"] for a in events[-2]["data"]["attempts"]], ["pass", "fail"])
        self.assertEqual(events[-2]["data"]["attempts"][0]["model"], "provider/vendor/model")
        self.assertEqual(events[-1]["data"]["signal"], "gate_failed")
        self.assertEqual(events[-1]["data"]["attempts"][0]["failed_checks"], ["verifying"])
        self.assertTrue(events[-1]["data"]["candidate_dirty"])

    def test_requested_routing_is_not_an_assignment_or_a_simulation(self):
        self.ctx.update(live_selector=False, decision_file=str(self.root / SECRET))
        self.ctx["selector_input"].update(requested_profile="eco", preference="balanced",
                                          required_tools=["repository", "shell"])
        self.ctx["verification_specs"] = [
            dict(role="tester", profile="pinned"),
            dict(role="reviewer", selection=dict(allowed_tiers=[2, 3], required_tools=["repository"])),
        ]
        self.start()
        self.step("PLAN_VALIDATED")
        self.ctx.update(assessment={"minimum_tier": 3}, candidates=[{"id": "fallback"}])
        self.step("MODEL_SELECTED", attempt_record=store.AttemptRecord(
            "model_select", 1, "ok", 2, 2, profile_id="fallback", result_json={"status": "assigned"}))
        self.step("EXECUTING")
        self.step("GATING")
        self.ctx["fix_minimum_tier_override"] = 2
        self.step("FIX_LOOP", reason="retry_with_gate_feedback_downgraded_to_eco", retry_count=1)
        events = self.cli("export")
        self.assert_contract(events)
        req = events[0]["data"]["selection_request"]
        self.assertTrue(req["decision_file_supplied"])
        self.assertFalse(req["live_requested"])
        self.assertEqual(req["profile"], "eco")
        self.assertEqual(req["required_tools"], ["repository", "shell"])
        selected = events[2]["data"]
        self.assertIsNone(selected["simulation"])
        self.assertEqual(selected["attempts"][0]["profile"], "fallback")
        self.assertEqual(selected["verification"][0]["profile"], "pinned")
        self.assertEqual(selected["verification"][1]["allowed_tiers"], [2, 3])
        self.assertEqual(selected["verification"][1]["required_tools"], ["repository"])
        retry = events[-1]["data"]
        self.assertEqual((retry["minimum_tier"], retry["fix_minimum_tier_override"]), (3, 2))
        self.assertEqual(retry["signal"], "downgrade")

    def test_preflight_reuse_unverified_log_and_approval_pause(self):
        self.start()
        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "VERIFYING"):
            self.step(state)
        command = dict(command=SECRET, exit_code=0, timed_out=False, log_path=SECRET,
                       test_log={"result": {"test_status": "unverified", "tests": 0, "file": SECRET}})
        proof = {"results": [command]}
        self.ctx["verification_preflight"] = proof
        self.step("GATING", attempt_record=store.AttemptRecord("verify:preflight", 1, "blocked", 1, 2,
                                                              result_json=proof))
        self.step("PAUSED_APPROVAL", reason="spec_change_requires_approval",
                  attempt_record=store.AttemptRecord("gate", 1, "paused", 2, 3,
                        result_json={"passed": False, "checks": {"verification": [command]}}))
        events = self.cli("export")
        self.assert_contract(events)
        preflight, gate = [e["data"]["attempts"][0] for e in events[-2:]]
        self.assertIsNone(gate["gate_passed"])
        original, reused = [r["command_evidence"][0] for r in (preflight, gate)]
        self.assertEqual(original, {**reused, "reused": False})
        self.assertTrue(reused["reused"])
        self.assertEqual((original["exit_code"], original["test_status"], original["test_count"]),
                         (0, "unverified", 0))

    def test_atomic_rollback_and_no_fake_backfill(self):
        self.start()
        self.conn.execute("DROP TABLE harness_events")
        self.conn.execute("DROP TABLE harness_stream")
        self.assertEqual(self.cli("status")[0]["unobserved_runs"], 1)
        self.cli("export", code=2)
        self.assertFalse(self.conn.execute("SELECT * FROM sqlite_master WHERE name='harness_events'").fetchall())
        store.connect(self.db).close()
        self.step("PLAN_VALIDATED")
        with self.assertRaises(store.InvalidTransitionError):
            self.step("DONE")
        self.conn.execute("""CREATE TRIGGER reject_capture BEFORE INSERT ON harness_events
            BEGIN SELECT RAISE(ABORT,'test rollback'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.step("MODEL_SELECTED", attempt_record=store.AttemptRecord("model_select", 1, "ok", 1, 2))
        self.assertEqual(store.load_run(self.conn, "r")["state"], "PLAN_VALIDATED")
        self.assertEqual(store.list_step_attempts(self.conn, "r"), [])
        self.assertEqual(len(store.list_transition_events(self.conn, "r")), 1)
        self.assertEqual(len(self.cli("export")), 1)
        self.assertEqual(self.cli("status")[0]["partial_runs"], 1)

    def test_cursor_resume_does_not_use_clock_or_cross_databases(self):
        self.start()
        self.step("PLAN_VALIDATED")
        self.step("MODEL_SELECTED")
        self.step("PAUSED_APPROVAL")
        first = self.cli("export", "--limit", "2")
        stream, pos = first[-1]["stream_id"], str(first[-1]["cursor"])
        self.assertEqual(len(first), 2)
        self.cli("export", "--after", pos, code=2)
        self.cli("export", "--after", pos, "--stream-id", "wrong", code=2)
        self.cli("export", "--after", "999", "--stream-id", stream, code=2)
        self.step("EXECUTING", reason="operator_approved", authorized=True)
        self.step("PAUSED_QUOTA", attempt_record=store.AttemptRecord("exec", 1, "quota_429", 2, 2))
        self.step("CANCELLED")
        rest = self.cli("export", "--after", pos, "--stream-id", stream)
        self.assertEqual(first + rest, self.cli("export"))
        self.assertEqual([e["data"]["signal"] for e in rest[-4:]],
                         ["paused_approval", "approval", "quota_429", "cancelled"])
        self.assertEqual(len({e["event_id"] for e in first + rest}), 7)

    def test_feedback_is_external_immutable_idempotent_and_not_approval(self):
        self.start()
        self.step("PLAN_VALIDATED")
        self.step("MODEL_SELECTED")
        self.step("PAUSED_APPROVAL")
        args = ["feedback", "--key", "judgment", "--origin", "held_out", "--verdict", "fail",
                "--evidence-sha256", "c"*64, "--target-event"]
        paused = self.cli("export")[-1]["event_id"]
        self.cli(*args, paused, code=2)
        for state in ("EXECUTING", "GATING", "DONE"):
            self.step(state, current_sha=B)
        before = store.load_run(self.conn, "r")
        self.cli(*args, paused, code=2)
        target = self.cli("export")[-1]["event_id"]
        self.assertTrue(self.cli(*args, target)[0]["inserted"])
        self.assertFalse(self.cli(*args, target)[0]["inserted"])
        self.cli(*args, target, "--category", "routing", code=2)
        self.assertEqual(store.load_run(self.conn, "r"), before)
        events = self.cli("export")
        self.assert_contract(events)
        self.assertEqual(events[-1]["kind"], "run.feedback")
        self.assertEqual(events[-1]["data"]["candidate_revision"], B)
        self.assertEqual(events[-1]["data"]["verdict"], "fail")
        self.assertEqual(events[-2]["data"]["state"], "DONE")

    def test_feedback_cannot_change_state_via_trigger(self):
        self.start()
        self.step("BLOCKED")
        target = self.cli("export")[-1]["event_id"]
        self.conn.execute("""CREATE TRIGGER tamper AFTER INSERT ON harness_events
            BEGIN UPDATE runs SET authorized=1; END""")
        self.cli("feedback", "--target-event", target, "--origin", "user", "--verdict", "pass",
                 "--key", "judgment", code=2)
        self.assertFalse(store.load_run(self.conn, "r")["authorized"])
        self.assertEqual(len(self.cli("export")), 2)

    def test_work_item_evidence_is_distinct_and_candidate_scoped(self):
        store.register_work_item(self.conn, work_item_id="i", project_id="p", title=SECRET, acceptance=[SECRET])
        with store.transaction(self.conn):
            work_items.select_candidate(self.conn, "i", A, ["tester"], SECRET, SECRET, 0)
        self.start(work_item_id="i")
        store.link_work_item(self.conn, "i", "r")
        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "VERIFYING"):
            self.step(state)
        self.ctx.update(verification_results={"tester": {"checked_sha": A, "verdict": "pass"}},
                        work_item_role_checkouts={"tester": A})
        self.step("GATING", attempt_record=store.AttemptRecord("verify:tester", 1, "ok", 1, 2, exit_code=0))
        with store.transaction(self.conn):
            work_items.select_candidate(self.conn, "i", B, ["tester"], SECRET, SECRET, 3, expected_seq=3)
        events = self.cli("export")
        self.assert_contract(events)
        goals = [e for e in events if e["kind"].startswith("work_item.")]
        self.assertEqual([e["kind"] for e in goals], ["work_item.started", "work_item.linked", "work_item.checked",
                                                       "work_item.goal_reached", "work_item.reopened"])
        self.assertEqual(goals[-2]["data"]["evidence"][0]["transition_seq"], 4)
        self.assertEqual(goals[-1]["data"]["candidate_revision"], B)

    def test_mock_cli_prompt_digest_and_codex_usage_are_per_attempt(self):
        worker = self.root / "mock"
        worker.write_text(f"""#!{sys.executable} -B
import json, sys
from pathlib import Path
sys.stdin.read()
print(json.dumps({{"type":"turn.completed","usage":{{"input_tokens":15, "output_tokens":7, "cached_input_tokens":4}}}}))
Path(sys.argv[sys.argv.index('-o')+1]).write_text(json.dumps(dict(status='completed', changed_files=[],
    commit_sha=None, test_summary='{SECRET}', remaining_issues=[], question=None)))
""")
        worker.chmod(0o700)
        req = CliRequest("r", "exec", str(self.root), "codex", "test-model", "high", SECRET,
                         resume_session_id=SECRET, log_dir=str(self.root / "logs"))
        result = run_cli(req, RunnerConfig(state_dir=self.root, codex_bin=str(worker)))
        self.assertEqual(result.status, "ok")
        result.request_metadata[0]["unexpected_field"] = SECRET
        result.request_metadata[0]["usage"]["unexpected_field"] = SECRET
        self.start()
        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
            self.step(state)
        self.step("GATING", attempt_record=store.AttemptRecord("exec", 2, "ok", 1, 2,
                  request_metadata=result.request_metadata, result_json=result.structured_output), retry_count=1)
        events = self.cli("export")
        self.assert_contract(events)
        attempt = events[-1]["data"]["attempts"][0]
        self.assertEqual(attempt["worker_status"], "completed")
        self.assertEqual(attempt["role"], "repair")
        request, = attempt["requests"]
        self.assertEqual(request["prompt_sha256"], sha256(SECRET.encode()).hexdigest())
        self.assertTrue(request["resumed"])
        self.assertEqual(request["requested_effort"], "high")
        self.assertEqual(request["usage"]["input_tokens"], 15)
        self.assertIsNone(request["usage"]["reported_cost_usd"])

    def test_agy_cli_reports_one_native_usage_total_without_response_or_cost(self):
        worker = self.root / "mock-agy"
        worker.write_text(f"""#!{sys.executable} -B
import json
print(json.dumps(dict(conversation_id={SECRET!r}, status="SUCCESS", duration_seconds=2, num_turns=8,
    response='{{"usage":{{"input_tokens":987654}}}}',
    structured_output=dict(status="completed", changed_files=[], commit_sha=None,
                           test_summary={SECRET!r}, remaining_issues=[], question=None),
    usage=dict(input_tokens=125, output_tokens=18, thinking_tokens=10, cache_read_tokens=500,
               total_tokens=143, cost=999, extra={SECRET!r}))))
""")
        worker.chmod(0o700)
        req = CliRequest("r", "exec", str(self.root), "agy", "test-model", "high", SECRET,
                         log_dir=str(self.root / "logs"))
        result = run_cli(req, RunnerConfig(state_dir=self.root, agy_bin=str(worker)))
        self.assertEqual(result.status, "ok")
        self.start()
        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "EXECUTING"):
            self.step(state)
        self.step("GATING", attempt_record=store.AttemptRecord(
            "exec", 1, "ok", 1, 2, executor="agy", model="test-model", request_metadata=result.request_metadata,
            result_json=result.structured_output))
        events = self.cli("export")
        self.assert_contract(events)
        request, = events[-1]["data"]["attempts"][0]["requests"]
        self.assertEqual(request["usage"], dict(source="agy", reported_steps=1, coverage="full_stream",
                         input_tokens=125, output_tokens=18, cached_input_tokens=500, reasoning_tokens=10,
                         cache_write_tokens=None, reported_cost_usd=None))
        self.assertIn("agy", json.loads(SCHEMA.read_bytes())["$defs"]["usage"]["properties"]["source"]["enum"])

    def test_agy_usage_rejects_non_native_truncated_and_ambiguous_output(self):
        path = self.root / "agy.log"
        event = dict(conversation_id="test", num_turns=1, status="ERROR", response="", error="quota",
                     usage=dict(input_tokens=9, output_tokens=0, cache_read_tokens=True, thinking_tokens=-1))

        def measure(text, interrupted=False):
            path.write_text(text)
            meta = {"usage": None}
            capture.observe_usage(meta, "agy", path, interrupted=interrupted)
            return meta["usage"]

        raw = json.dumps(event)
        partial = measure(raw)
        self.assertEqual(partial["coverage"], "partial_stream")
        self.assertEqual((partial["input_tokens"], partial["output_tokens"]), (9, 0))
        for field in ("reasoning_tokens", "cached_input_tokens", "cache_write_tokens", "reported_cost_usd"):
            self.assertIsNone(partial[field])
        good = json.dumps(dict(event, status="SUCCESS", error=None))
        self.assertEqual(measure(good, True)["coverage"], "partial_stream")
        for invalid in (raw[:-1], raw + "\n" + raw, json.dumps({"usage": event["usage"]}),
                        json.dumps(dict(event, command={"name": "usage"})),
                        json.dumps(dict(event, usage=None, response=raw, structured_output=event)),
                        json.dumps(dict(event, usage={"input_tokens": 2**63})), "[]"):
            with self.subTest(invalid=invalid):
                self.assertIsNone(measure(invalid))
        for limit in ("MAX_LINE_BYTES", "MAX_LOG_BYTES"):
            with patch.object(capture, limit, len(raw) - 1):
                self.assertIsNone(measure(raw))

    def test_unknown_invalid_and_partial_accounting(self):
        path = self.root / "out"
        meta = {"usage": None}
        capture.observe_usage(meta, "agy", path)
        self.assertIsNone(meta["usage"])
        rows = [dict(type="step_finish", part=dict(id=str(n),
                     tokens={"input": n, "output": 2, "cache": {"read": 1, "write": 3}}, cost=p))
                for n, p in [(5, 0), (7, .25)]]
        # Both steps matter even if only one appears in the CLI result parser's 64 KiB tail.
        path.write_text("\n".join(map(json.dumps, [rows[0], {"type":"text", "value": "x"*70000}, rows[1]])))
        capture.observe_usage(meta, "opencode", path)
        self.assertEqual(meta["usage"]["coverage"], "full_stream")
        self.assertEqual(meta["usage"]["input_tokens"], 12)
        self.assertEqual(meta["usage"]["cache_write_tokens"], 6)
        self.assertEqual(meta["usage"]["reported_steps"], 2)
        self.assertEqual(meta["usage"]["reported_cost_usd"], .25)
        with patch.object(capture, "MAX_LINE_BYTES", 1024):
            capture.observe_usage(meta, "opencode", path)
        self.assertEqual(meta["usage"]["coverage"], "partial_stream")
        self.assertEqual(meta["usage"]["input_tokens"], 12)
        with patch.object(capture, "MAX_LOG_BYTES", 1024):
            capture.observe_usage(meta, "opencode", path)
        self.assertEqual(meta["usage"]["coverage"], "partial_stream")
        self.assertEqual(meta["usage"]["input_tokens"], 5)
        self.assertEqual(meta["usage"]["reported_cost_usd"], 0)
        path.write_text("\n".join(map(json.dumps, rows + rows)))
        capture.observe_usage(meta, "opencode", path)
        self.assertEqual(meta["usage"]["reported_steps"], 2)
        self.assertEqual(meta["usage"]["coverage"], "partial_stream")
        rows[0]["part"].update(tokens={"input": True, "output": -2}, cost=float("nan"))
        path.write_text("\n".join(map(json.dumps, rows)))
        capture.observe_usage(meta, "opencode", path)
        self.assertIsNone(meta["usage"]["reported_cost_usd"])
        self.assertIsNone(meta["usage"]["input_tokens"])
        self.assertIsNone(meta["usage"]["output_tokens"])

    def test_read_only_commands_never_initialize_missing_db_or_follow_symlinks(self):
        original = self.db
        self.db = self.root / "missing.sqlite3"
        self.cli("status", code=2)
        self.assertFalse(self.db.exists())
        self.db.symlink_to(original)
        self.cli("status", code=2)
        self.db = original
        self.start()
        self.conn.close()
        self.db.chmod(0o400)
        try:
            self.assertEqual(self.cli("status")[0]["runs"], 1)
            self.assertEqual(self.cli("export")[0]["kind"], "run.created")
            for suffix in ("-wal", "-shm"):
                self.assertFalse(Path(str(self.db) + suffix).exists())
        finally:
            self.db.chmod(0o600)
