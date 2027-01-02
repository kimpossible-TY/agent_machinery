"""Historical snapshots must never change the live feed or upgrade weak evidence."""
from contextlib import redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from omb_runner import harness_capture as capture, harness_data as cli, store, work_items

A, B = "a" * 40, "b" * 40
SECRET = "private-text-that-must-stay-out"
SCHEMAS = Path(capture.__file__).parent / "schemas"


class HistoricalCapture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = self.root / "store 1#.sqlite3"
        self.conn = store.connect(self.db)
        self.addCleanup(self.conn.close)
        self.output = self.root / "archive"
        self.ctx = dict(dry_run=False, review_only=False, human_note=SECRET,
                        task_snapshot=dict(goal=SECRET, acceptance=[SECRET], verification=[], write_paths=[]))

    def start(self, rid="r", **kwargs):
        store.create_run(self.conn, run_id=rid, plan_id="plan", task_id="t", repo_root=str(self.root),
                         base_sha=A, context=self.ctx, now=100, authorized=True, **kwargs)

    def step(self, state, *attempts, rid="r", at=110, **kwargs):
        store.commit_step(self.conn, rid, next_state=state, attempt_records=list(attempts),
                          context=self.ctx, reason=SECRET, now=at, **kwargs)

    def make_old(self):
        # A pre-instrumentation DB has neither new table.
        self.conn.execute("DROP TABLE harness_events")
        self.conn.execute("DROP TABLE harness_stream")

    def ready(self):
        self.start()
        self.step("PLAN_VALIDATED")
        self.step("MODEL_SELECTED", store.AttemptRecord("model_select", 1, "ok", 110, 110,
            executor="model-selector", model="provider/selected", profile_id="planned",
            result_json=dict(policy_version="v3", selection={"id": "planned"}, fallbacks=[{"id": "other"}],
                             assessment={"minimum_tier": 2}, free_text=SECRET)))
        self.step("EXECUTING")

    def command(self, *args, code=0):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            actual = cli.main(["--db", str(self.db), "backfill", *map(str, args)])
        self.assertEqual(actual, code, err.getvalue())
        self.assertNotIn(SECRET, out.getvalue() + err.getvalue())
        return json.loads(out.getvalue()) if not code else None

    def publish(self, *args):
        result = self.command("--output", self.output, *args)
        folder = Path(result["directory"])
        report = json.loads((folder / "quality.json").read_bytes())
        sets = []
        for name in ["runs.jsonl", "work-items.jsonl"]:
            content = (folder / name).read_bytes()
            self.assertNotIn(SECRET.encode(), content)
            self.assertNotIn(str(self.root).encode(), content)
            self.assertEqual(report["files"][name]["sha256"], sha256(content).hexdigest())
            self.assertEqual((folder / name).stat().st_mode & 0o077, 0)
            sets.append([json.loads(line) for line in content.splitlines()])
        return report, *sets

    def test_read_only_no_fabricated_harness_snapshot_or_prompt(self):
        self.ready()
        self.step("GATING", store.AttemptRecord("exec", 1, "ok", 110, 110, model="provider/actual",
                  executor="agy", profile_id="other", cli_session_id=SECRET,
                  result_json=dict(status="completed", answer=SECRET)))
        self.make_old()
        before = list(self.conn.iterdump())
        with patch.object(capture, "code_hash", side_effect=AssertionError("no present-day fingerprint")):
            audit = self.command()
            self.assertFalse(self.output.exists())
            manifest, runs, _ = self.publish()
        self.assertEqual(before, list(self.conn.iterdump()))
        self.assertEqual(audit, manifest)
        self.assertEqual(audit["coverage"]["historical_runs"], 1)
        self.assertEqual(audit["cohorts"], {"nonterminal": 1})
        record, = runs
        self.assertEqual(record["kind"], "run.history")
        self.assertNotIn("code_sha256", json.dumps(record))
        self.assertNotIn("prompt_sha256", json.dumps(record))
        selection, execution = record["attempts"]
        self.assertEqual(selection["selection"]["candidate_order"], ["planned", "other"])
        self.assertEqual(execution["attempt"]["model"], "provider/actual")
        self.assertEqual(execution["attempt"]["requests"], [])
        self.assertEqual(execution["log_status"], "not_requested")

    def test_only_unobserved_runs_are_counted_even_if_partial_run_was_resumed(self):
        self.start("historical")
        self.start("partial")
        self.conn.execute("DELETE FROM harness_events")
        self.step("PLAN_VALIDATED", rid="partial")
        self.start("live")
        before = list(cli.events(self.conn))
        report, runs, _ = self.publish()
        self.assertEqual([r["run_id"] for r in runs], ["historical"])
        self.assertEqual(report["coverage"], dict(total_runs=3, historical_runs=1, excluded_live=1, excluded_partial=1))
        self.assertEqual(before, list(cli.events(self.conn)))

    def test_idempotent_snapshots_never_overwrite_mutated_data(self):
        self.start()
        self.make_old()
        first = self.command("--output", self.output)
        self.assertTrue(first["created"])
        self.assertEqual(self.command("--output", self.output), {**first, "created": False})
        folder = Path(first["directory"])
        data = folder / "runs.jsonl"
        data.write_text("tampered")
        self.command("--output", self.output, code=2)
        self.assertEqual(data.read_text(), "tampered")
        self.assertEqual(list(self.output.resolve().iterdir()), [folder])

    def test_same_second_parallel_attempts_keep_explicit_link_distinct(self):
        self.ready()
        self.step("VERIFYING")
        reports = [store.AttemptRecord(f"verify:role:{i}", 1, "ok", 110, 110, exit_code=0, model="test",
                    result_json=dict(verdict="pass", unverified_items=[SECRET] if i else [])) for i in range(3)]
        self.step("GATING", *reports)
        self.make_old()
        report, runs, _ = self.publish()
        records = runs[0]["attempts"][1:]
        self.assertEqual([a["link"] for a in records], ["inferred_batch", "inferred_batch", "direct"])
        self.assertEqual([a["transition_seq"] for a in records], [5, 5, 5])
        self.assertEqual(report["pass_advisory"], {"has_unverified": 2, "none_reported": 1})
        self.assertEqual(len({a["attempt"]["id"] for a in records}), 3)
        # Same time alone cannot justify linking an attempt of another phase.
        self.conn.execute("UPDATE step_attempts SET step_name='exec' WHERE id=2")
        report, runs, _ = self.publish()
        self.assertEqual(report["attempt_links"]["unlinked"], 2)
        self.assertEqual(runs[0]["quality"]["cohort"], "conflict")
        self.assertIsNone(runs[0]["attempts"][1]["transition_seq"])

    def test_delivery_states_are_visible_in_live_and_historical_records(self):
        from omb_runner import dashboard, harness_history
        schema = json.loads((SCHEMAS / "harness-event-v1.schema.json").read_text())
        for state in ("DELIVER_PREPUSH", "DELIVER_PUSH", "DELIVER_SYNC", "DELIVER_PUBLISH"):
            with self.subTest(state=state):
                self.assertIn(state, harness_history.STATES)
                self.assertIn(state, dashboard._STAGE_RANK)
                self.assertIn(state, schema["$defs"]["state"]["enum"])

    def test_deliver_gate_history_binds_publication_after_pause_to_same_candidate(self):
        self.ready()
        self.step("GATING", current_sha=A)
        gate = dict(passed=True, checks={"repo_status": {"dirty": False, "head": A}})
        self.step("DELIVER_PUBLISH", store.AttemptRecord("gate", 1, "ok", 110, 110,
                                                       exit_code=0, result_json=gate))
        self.step("PAUSED_APPROVAL")
        self.step("DELIVER_PUBLISH")
        published = dict(status="published", candidate_sha=A, github_status="success")
        self.step("DONE", store.AttemptRecord("deliver_publish", 1, "ok", 110, 110,
                                             exit_code=0, result_json=published))
        self.make_old()
        _, runs, _ = self.publish()
        self.assertEqual(runs[0]["quality"]["gate_evidence"], "matched_clean")
        self.assertNotIn("done_without_gate_proof", runs[0]["quality"]["issues"])
        self.conn.execute("UPDATE step_attempts SET result_json=? WHERE step_name='deliver_publish'",
                          (json.dumps({**published, "candidate_sha": B}),))
        _, runs, _ = self.publish()
        self.assertIn("done_without_gate_proof", runs[0]["quality"]["issues"])

    def test_publication_takeover_preserves_gate_only_across_recovery_steps(self):
        self.ready()
        self.step("GATING", current_sha=A)
        gate = dict(passed=True, checks={"repo_status": {"dirty": False, "head": A}})
        self.step("DELIVER_PUBLISH", store.AttemptRecord("gate", 1, "ok", 110, 110,
                                                       exit_code=0, result_json=gate))
        for reason in ("delivery_interrupted", "publication_owner_replaced", "publication_owner_replaced"):
            store.commit_step(self.conn, "r", next_state="DELIVER_PUBLISH", context=self.ctx,
                              reason=reason, now=110)
        self.step("DONE", store.AttemptRecord(
            "deliver_publish", 1, "ok", 110, 110, exit_code=0,
            result_json=dict(status="published", candidate_sha=A, github_status="success")))
        self.make_old()
        _, runs, _ = self.publish()
        self.assertEqual(runs[0]["quality"]["gate_evidence"], "matched_clean")
        self.assertTrue(runs[0]["quality"]["gate_baseline"])

        self.conn.execute("UPDATE transition_events SET reason='unrelated' WHERE reason='delivery_interrupted'")
        _, runs, _ = self.publish()
        self.assertEqual(runs[0]["quality"]["gate_evidence"], "unproven")
        self.assertFalse(runs[0]["quality"]["gate_baseline"])

    def test_gate_requires_exact_head_clean_state_and_direct_pass(self):
        self.ready()
        self.step("GATING")
        evidence = dict(passed=True, checks={"repo_status": {"dirty": False, "head": A}},
                        advisory_unverified={"tester": [SECRET]})
        self.step("DONE", store.AttemptRecord("gate", 1, "ok", 110, 110, exit_code=0, result_json=evidence))
        self.make_old()
        report, runs, _ = self.publish()
        self.assertTrue(runs[0]["quality"]["gate_baseline"])
        self.assertEqual(report["gate_baseline_advisory"], {"has_unverified": 1})
        self.assertEqual(runs[0]["attempts"][-1]["gate"]["advisory_roles"], ["tester"])
        for dirty, sha, expected in [(True, A, "matched_dirty"), (False, B, "unproven"),
                                     (None, A, "unproven"), (False, A, "matched_clean")]:
            evidence["checks"]["repo_status"].update(dirty=dirty, head=sha)
            evidence.pop("advisory_unverified", None)
            self.conn.execute("UPDATE step_attempts SET result_json=? WHERE step_name='gate'", (json.dumps(evidence),))
            report, runs, _ = self.publish()
            self.assertEqual(runs[0]["quality"]["gate_evidence"], expected)
            self.assertEqual(report["totals"]["gate_baseline"], int(expected == "matched_clean"))
            self.assertEqual(runs[0]["quality"]["final_advisory"], "not_recorded")
        self.conn.execute("UPDATE step_attempts SET exit_code=1 WHERE step_name='gate'")
        self.assertEqual(self.command()["issues"]["done_without_gate_proof"], 1)
        self.conn.execute("UPDATE transition_events SET to_state='EXECUTING' WHERE to_state='DONE'")
        report, runs, _ = self.publish()
        self.assertEqual(runs[0]["state"], "DONE")
        self.assertEqual(runs[0]["transitions"][-1]["state"], "EXECUTING")
        self.assertEqual(report["issues"], {"done_without_gate_proof": 1, "state_mismatch": 1})
        self.assertEqual(report["cohorts"], {"conflict": 1})

    def test_simulation_and_unknown_authorization_do_not_enter_gate_baseline(self):
        self.ready()
        self.step("GATING")
        self.step("DONE", store.AttemptRecord("gate", 1, "ok", 110, 110, exit_code=0,
                result_json=dict(passed=True, checks={"repo_status": {"dirty": False, "head": A}})))
        self.make_old()
        self.conn.execute("""UPDATE step_attempts SET result_json='{"simulation":true}' WHERE step_name='model_select'""")
        report = self.command()
        self.assertEqual(report["gates"], {"matched_clean": 1})
        self.assertEqual(report["cohorts"], {"dry_or_simulated": 1})
        self.assertEqual(report["totals"]["gate_baseline"], 0)
        self.conn.execute("UPDATE step_attempts SET result_json=NULL WHERE step_name='model_select'")
        self.conn.execute("UPDATE runs SET authorized=0")
        self.assertEqual(self.command()["cohorts"], {"unconfirmed_execution": 1})

    def test_malformed_evidence_and_broken_joins_are_not_silently_dropped(self):
        self.ready()
        self.make_old()
        self.conn.execute("UPDATE step_attempts SET result_json='private malformed'")
        self.conn.execute("UPDATE runs SET context_json='not json'")
        self.conn.execute("UPDATE transition_events SET from_state='GATING' WHERE seq=1")
        report = self.command()
        self.assertEqual(report["issues"], {"chain_gap": 1, "invalid_attempt_result": 1, "invalid_context": 1})
        self.conn.execute("PRAGMA foreign_keys=OFF")
        self.conn.execute("UPDATE step_attempts SET run_id='orphan'")
        self.command("--output", self.output, code=2)
        self.assertEqual(list(self.output.resolve().iterdir()), [])

    def test_attempt_link_must_belong_to_its_run(self):
        self.ready()
        self.start("other")
        self.step("PLAN_VALIDATED", store.AttemptRecord("init", 1, "ok", 110, 110), rid="other")
        self.make_old()
        self.conn.execute("UPDATE transition_events SET attempt_id=2 WHERE run_id='r' AND attempt_id=1")
        report, runs, _ = self.publish()
        by_id = {r["run_id"]: r for r in runs}
        self.assertEqual(report["issues"], {"invalid_pointer": 1, "unlinked_attempt": 1})
        self.assertIsNone(by_id["r"]["attempts"][0]["transition_seq"])
        self.assertEqual(by_id["other"]["attempts"][0]["link"], "direct")

    def test_fix_loop_role_and_command_reuse_are_bound_to_the_right_round(self):
        self.ready()
        self.step("VERIFYING", store.AttemptRecord("exec", 1, "ok", 110, 110, model="a"))
        results = [dict(command=SECRET, log_path=SECRET, exit_code=0,
                        test_log={"result": {"test_status": "passed", "tests": 3}})]
        self.step("GATING", store.AttemptRecord("verify:preflight", 1, "ok", 110, 110,
                                             result_json={"results": results}))
        self.step("FIX_LOOP", store.AttemptRecord("gate", 1, "failed", 110, 110,
                  result_json={"passed": False, "checks": {"verification": results}}), retry_count=1)
        self.step("EXECUTING")
        self.step("GATING", store.AttemptRecord("exec", 2, "ok", 110, 110, model="b"))
        self.step("BLOCKED", store.AttemptRecord("gate", 2, "failed", 110, 110,
                  result_json={"passed": False, "checks": {"verification": results}}))
        self.make_old()
        report, runs, _ = self.publish()
        attempts = [a["attempt"] for a in runs[0]["attempts"]]
        self.assertEqual([a["role"] for a in attempts if a["step"] == "exec"], ["implementation", "repair"])
        self.assertEqual([c["reused"] for a in attempts for c in a["command_evidence"]], [False, True, False])
        self.assertEqual(report["totals"]["reused_command_records"], 1)

    def log_attempt(self, *, executor="opencode", exit_code=0, suffix=""):
        self.ready()
        expected = self.root / "runs" / "r" / "logs" / f"exec-attempt-1{suffix}.stdout.log"
        expected.parent.mkdir(parents=True)
        # Stored prefix can be obsolete. It must never be opened.
        original = self.root / "old" / "runs" / "r" / "logs" / expected.name
        self.step("GATING", store.AttemptRecord("exec", 1, "ok", 110, 110, model="mock", executor=executor,
                                               exit_code=exit_code, stdout_log_path=str(original)))
        self.make_old()
        return expected, original

    def test_usage_from_log_reserved_after_a_restarted_attempt(self):
        path, _ = self.log_attempt(executor="codex", suffix=".run-0123456789abcdef")
        path.write_text(json.dumps(dict(type="turn.completed", usage={"input_tokens": 42, "output_tokens": 3})))
        os.utime(path, (110, 110))
        self.assertEqual(self.command("--with-usage")["model_attempts"]["full_tokens"], 1)

    def test_log_usage_is_opt_in_and_does_not_create_a_fake_request(self):
        path, _ = self.log_attempt()
        path.write_text(json.dumps(dict(type="step_finish", part=dict(
            id="step", tokens={"input": 0, "output": 2, "cache": {"read": 0}}, cost=0, text=SECRET))))
        os.utime(path, (110, 110))
        with patch.object(capture, "_accounting", side_effect=AssertionError("log scan without opt in")):
            self.assertEqual(self.command()["model_attempts"]["logs"], {"not_requested": 1})
        manifest, runs, _ = self.publish("--with-usage")
        self.assertEqual(manifest["model_attempts"]["full_tokens"], 1)
        self.assertEqual(manifest["model_attempts"]["full_cost"], 1)
        self.assertEqual(runs[0]["quality"]["cost_coverage"], "all")
        entry = runs[0]["attempts"][-1]
        self.assertEqual(entry["usage"]["reported_cost_usd"], 0)
        self.assertEqual(entry["attempt"]["requests"], [])
        self.conn.execute("UPDATE step_attempts SET exit_code=4 WHERE step_name='exec'")
        manifest, runs, _ = self.publish("--with-usage")
        self.assertEqual(manifest["model_attempts"]["logs"], {"partial_stream": 1})
        self.assertEqual(manifest["model_attempts"]["full_cost"], 0)
        self.assertEqual(runs[0]["quality"]["token_coverage"], "none")
        self.assertEqual(runs[0]["attempts"][-1]["usage"]["input_tokens"], 0)

    def test_agy_backfill_preserves_tokens_and_never_infers_price_from_usage(self):
        path, _ = self.log_attempt(executor="agy")
        path.write_text(json.dumps(dict(conversation_id=SECRET, status="SUCCESS", num_turns=7, response=SECRET,
            usage=dict(input_tokens=97, output_tokens=19, cache_read_tokens=300, thinking_tokens=11,
                       total_tokens=116))))
        os.utime(path, (110, 110))
        report, runs, _ = self.publish("--with-usage")
        self.validate_schema(runs)
        self.assertEqual(report["model_attempts"]["full_tokens"], 1)
        self.assertEqual(report["model_attempts"]["full_cost"], 0)
        attempt = runs[0]["attempts"][-1]
        self.assertEqual(attempt["attempt"]["requests"], [])
        self.assertEqual(attempt["usage"]["source"], "agy")
        self.assertEqual(attempt["usage"]["cached_input_tokens"], 300)
        self.assertIsNone(attempt["usage"]["reported_cost_usd"])

    def test_multi_model_run_requires_every_attempt_for_complete_coverage(self):
        self.ready()
        path = self.root / "runs/r/logs/exec-attempt-1.stdout.log"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(dict(type="step_finish", part=dict(
            id="step", tokens={"input": 100, "output": 5}, cost=0.005))))
        os.utime(path, (110, 110))
        self.step("VERIFYING", store.AttemptRecord("exec", 1, "ok", 110, 110, model="provider/worker",
                  executor="opencode", stdout_log_path=str(path), exit_code=0))
        self.step("GATING", store.AttemptRecord("verify:tester", 1, "ok", 110, 110,
                  model="verifier", executor="agy", exit_code=0))
        self.make_old()
        self.assertEqual(self.command()["run_usage"]["token_coverage"], {"not_requested": 1})
        manifest, runs, _ = self.publish("--with-usage")
        self.assertEqual(manifest["model_attempts"]["attempts"], 2)
        self.assertEqual(manifest["model_attempts"]["full_cost"], 1)
        self.assertEqual(manifest["run_usage"]["token_coverage"], {"some": 1})
        self.assertEqual(manifest["run_usage"]["cost_coverage"], {"some": 1})
        self.assertEqual(runs[0]["quality"]["model_attempts"], 2)
        self.validate_schema(runs)

    def test_logs_reject_wrong_root_symlinks_stale_files_and_wrong_step(self):
        path, original = self.log_attempt(executor="codex")
        original.parent.mkdir(parents=True)
        original.write_text(json.dumps(dict(type="turn.completed", usage={"input_tokens": 42})))
        os.utime(original, (110, 110))
        def check(reason):
            with patch.object(capture, "_accounting", side_effect=AssertionError("unsafe read")):
                self.assertEqual(self.command("--with-usage")["model_attempts"]["logs"], {reason: 1})
        check("missing")
        path.symlink_to(original)
        check("unreadable")
        path.unlink()
        path.parent.rmdir()
        path.parent.symlink_to(original.parent, target_is_directory=True)
        check("unreadable")
        path.parent.unlink()
        path.parent.mkdir()
        os.link(original, path)
        check("unsafe")
        path.unlink()
        path.write_text(original.read_text())
        check("outside_window")
        self.conn.execute("UPDATE step_attempts SET stdout_log_path=? WHERE step_name='exec'",
                          (str(path.with_name("exec-attempt-7.stdout.log")),))
        check("unsafe")

    def test_repeated_log_references_never_double_count(self):
        path, original = self.log_attempt()
        path.write_text("{}")
        os.utime(path, (110, 110))
        self.conn.execute("""INSERT INTO step_attempts(run_id,step_name,attempt,executor,model,status,
                          stdout_log_path,started_at,finished_at,exit_code)
                          VALUES('r','exec',1,'opencode','mock','ok',?,110,110,0)""", (str(original),))
        report = self.command("--with-usage")
        self.assertEqual(report["model_attempts"]["logs"], {"ambiguous": 2})
        self.assertEqual(report["issues"]["duplicate_attempt_number"], 1)

    def test_shared_pm_goal_retains_replay_references_without_copying_names_or_claiming_success(self):
        store.register_work_item(self.conn, work_item_id="i", project_id="p", title=SECRET, acceptance=[SECRET])
        with store.transaction(self.conn):
            work_items.select_candidate(self.conn, "i", A, ["tester"], SECRET, SECRET, 100)
        self.start(work_item_id="i")
        self.start("r2", work_item_id="i")
        for state in ("PLAN_VALIDATED", "MODEL_SELECTED", "VERIFYING"):
            self.step(state)
        self.ctx.update(verification_results={"tester": {"checked_sha": A, "verdict": "pass"}},
                        work_item_role_checkouts={"tester": A})
        self.step("GATING", store.AttemptRecord("verify:tester", 1, "ok", 110, 110, exit_code=0))
        with store.transaction(self.conn):
            work_items.select_candidate(self.conn, "i", B, ["tester"], SECRET, SECRET, 111, expected_seq=3)
        self.make_old()
        report, runs, items = self.publish()
        self.assertEqual(report["totals"]["work_item_links"], 2)
        self.assertEqual(report["totals"]["gate_baseline"], 0)
        self.assertEqual([e["action"] for e in items], ["started", "checked", "goal_reached", "reopened"])
        self.assertTrue(items[-2]["evidence"][0]["resolved"])
        self.assertEqual(items[-1]["candidate_revision"], B)
        self.assertEqual([r["work_item_ids"] for r in runs], [["i"], ["i"]])
        self.validate_schema(runs + items)

    def validate_schema(self, records):
        schema = json.loads((SCHEMAS/"harness-history-v1.schema.json").read_text())
        for r in records:
            definition = "run" if r["kind"] == "run.history" else "work"
            self.assertEqual(set(r), set(schema["$defs"][definition]["required"]))
        try:
            from jsonschema import Draft202012Validator
            from referencing import Registry, Resource
        except ImportError:
            return
        name = "harness-event-v1.schema.json"
        registry = Registry().with_resource(name, Resource.from_contents(json.loads((SCHEMAS/name).read_text())))
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema, registry=registry)
        for record in records:
            validator.validate(record)
            self.assertFalse(validator.is_valid({**record, "session_id": SECRET}))
