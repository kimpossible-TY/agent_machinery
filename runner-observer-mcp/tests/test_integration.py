"""Integration regressions at the public MCP and durable consumer boundaries."""
from contextlib import closing
import base64
import sqlite3
import dataclasses
import json

from test_observer import (
    Reader, ObserverTestBase, ObserverError, NOW, SHA_A, SHA_B, FP_F, FP_G,
    ShadowEvaluator, events_mod, server_mod,
)


class IntegrationTests(ObserverTestBase):
    def test_uncertain_base_sync_identifies_merge_even_before_pending_sha_field(self):
        context = {"pending_approval_step": "DELIVER_SYNC", "deliver_base_sync": {"new_head": SHA_B}}
        self.paused_run("sync", reason="push_uncertain", current_sha=SHA_A, context=context)
        item = self.reader().get_run("lagrangian", "sync")["item"]
        self.assertEqual(item["candidate_sha"], SHA_B)

    def test_deliver_push_recheck_is_bound_to_the_pending_repair(self):
        self._check_push("DELIVER_PUSH")

    def test_registered_prepush_recheck_identifies_the_unpublished_commit(self):
        self._check_push("DELIVER_PREPUSH")

    def _check_push(self, stage):
        from dispatch import current_hint
        reader = self.reader()
        for kind in ("control_plane", "spec"):
            pending = {"sha": SHA_B, "fingerprint": FP_F}
            context = {"merge_candidate": {"candidate_sha": SHA_A}, "pending_approval_step": stage,
                       "deliver_pending_push_sha": SHA_B, f"pending_{kind}_approval": pending}
            self.paused_run(kind, reason=f"{kind}_change_requires_approval", current_sha=SHA_B, context=context)
            view = reader.get_run("lagrangian", kind)
            item = view["item"]
            self.assertEqual(item["pause"]["action"], f"approve_{kind}_change")
            self.assertIsNotNone(current_hint(reader, item))
            proof = events_mod.Evidence(kind, item["pause"]["occurrence"], SHA_B, NOW, FP_F,
                                        generation="gen-1", project="lagrangian")
            self.assertTrue(events_mod.evaluate_notification(view, proof, now=NOW)["display"])
            for change in ({"fingerprint": FP_G}, {"candidate_sha": SHA_A}):
                stale = dataclasses.replace(proof, **change)
                self.assertFalse(events_mod.evaluate_notification(view, stale, now=NOW)["display"])
            for change in ({"deliver_pending_push_sha": SHA_A}, {f"pending_{kind}_approval": {"sha": SHA_B}}):
                self.update_run(kind, context={**context, **change})
                self.assertIsNone(current_hint(reader, reader.get_run("lagrangian", kind)["item"]))

    def test_model_projection_preserves_execution_facts(self):
        models = ["meta/muse-ember-1.1", "amazon-bedrock/global.amazon.ergo-1.0",
                  "/private/credential", "unknown/model"]
        for index, model in enumerate(models):
            with self.subTest(model=model):
                run_id = f"projection-{index}"
                self.add_run(run_id, state="EXECUTING")
                self.add_attempt(run_id, "model_select", model=model)
                self.add_attempt(run_id, "exec", model=model, exit_code=7)
                item = self.reader().get_run("lagrangian", run_id)["item"]
                expected = model if index < 2 else None
                self.assertEqual(item["selection"]["model"], expected)
                self.assertEqual(item["execution"]["model"], expected)
                self.assertEqual(item["attempts"][-1]["exit_code"], 7)
                self.assertEqual(item["execution"]["finished_at"], 1000)

    def test_cursor_signing_counts_toward_call_deadline(self):
        self.paused_run("first")
        self.paused_run("second")
        reader = Reader(self.config, time_fn=self.clock.time, monotonic_fn=self.clock.time)
        sign = reader._encode_cursor

        def slow_sign(payload):
            token = sign(payload)
            self.clock.now += 3
            return token

        reader._encode_cursor = slow_sign
        for call in (reader.list_events, reader.list_runs):
            with self.subTest(call=call.__name__), self.assertRaises(ObserverError) as error:
                call("lagrangian", limit=1)
            self.assertEqual(error.exception.code, "deadline_exceeded")

    def test_replaced_database_cannot_sign_old_run_snapshot(self):
        self.paused_run("one")
        self.paused_run("two")
        reader = self.reader()
        sign = reader._encode_cursor
        replacement = self.tmpdir / "replacement.db"
        with closing(sqlite3.connect(replacement)) as other:
            self.conn.backup(other)

        def replace_before_sign(payload):
            replacement.replace(self.db)
            return sign(payload)

        reader._encode_cursor = replace_before_sign
        with self.assertRaises(ObserverError) as error:
            reader.list_runs("lagrangian", limit=1)
        self.assertEqual(error.exception.code, "cursor_expired")

    def test_public_response_generation_uses_original_deadline(self):
        self.paused_run("slow")
        reader = Reader(self.config, time_fn=self.clock.time, monotonic_fn=self.clock.time)
        server = server_mod.RpcServer(self.config, reader=reader)
        tool_ok = server._tool_ok

        def late_response(payload):
            self.clock.now += 3
            return tool_ok(payload)

        server._tool_ok = late_response
        result = self.call(server, "get_run", run_id="slow")
        self.assertEqual(result["error"]["code"], "deadline_exceeded")

    def test_unseen_deletion_expires_only_the_committed_project_cursor(self):
        self.paused_run("mine")
        reader = self.reader()
        cursor = reader.list_events("lagrangian")["page"]["next_cursor"]
        cursor = reader.list_events("lagrangian", after=cursor)["page"]["next_cursor"]
        self.add_run("other", canonical="/other")
        other = self.add_event("other", "EXECUTING", "PAUSED_APPROVAL")
        self.conn.execute("DELETE FROM transition_events WHERE seq=?", (other,))
        self.conn.commit()
        missed = self.add_event("mine", "EXECUTING", "PAUSED_APPROVAL")
        self.add_event("mine", "PAUSED_APPROVAL", "EXECUTING")
        self.conn.execute("DELETE FROM transition_events WHERE seq=?", (missed,))
        self.conn.rollback()
        self.assertEqual(reader.list_events("lagrangian", after=cursor)["items"][0]["seq"], missed)
        self.conn.execute("DELETE FROM transition_events WHERE seq=?", (missed,))
        self.conn.commit()
        with self.assertRaisesRegex(ObserverError, "cursor_expired"):
            self.reader().list_events("lagrangian", after=cursor)
        fresh = reader.list_events("lagrangian")
        self.assertEqual(reader.list_events("lagrangian", after=fresh["page"]["next_cursor"])["items"], [])

    def test_legacy_database_requires_writer_upgrade_for_event_replay(self):
        self.paused_run("legacy")
        self.conn.execute("DROP TRIGGER mark_transition_deletion")
        self.conn.commit()
        reader = self.reader()
        self.assertEqual(reader.get_run("lagrangian", "legacy")["item"]["run_id"], "legacy")
        with self.assertRaisesRegex(ObserverError, "unsupported_schema"):
            reader.list_events("lagrangian")

    def test_slow_evidence_lookup_cannot_consume_a_milestone(self):
        self.paused_run("slow-proof")
        reader, store = self.reader(), self.store()
        item = reader.get_run("lagrangian", "slow-proof")["item"]
        proof = events_mod.Evidence("slow-proof", item["pause"]["occurrence"], item["current_sha"],
                                    NOW, project="lagrangian", generation="gen-1")
        provider = events_mod.StaticEvidenceProvider()
        host = ShadowEvaluator(reader, store, provider, time_fn=self.clock.time)

        def lookup(run_id, start):
            self.clock.now += 3
            return proof

        provider.current = lookup
        self.clock.now = NOW + 119
        self.assertEqual(host.observe("lagrangian")[0]["reason"], "stale_evidence")
        self.clock.now = NOW
        display = host.observe("lagrangian")[0]["display_id"]
        for action, field in [(host.acknowledge, "acknowledged_at"),
                              (host.record_receipt, "receipt_at")]:
            self.clock.now = NOW + 119
            with self.assertRaisesRegex(ObserverError, "evidence_unavailable"):
                action(display)
            self.assertIsNone(store.get(display)[field])
            self.clock.now = NOW + 5
            action(display)
        self.clock.now = NOW + 119
        self.assertEqual(host.refetch(display, "lagrangian")["error"], "evidence_unavailable")
        self.assertIsNone(store.get(display)["refetched_at"])

    def test_writer_composite_selector_id_preserves_public_run_and_shadow_pause(self):
        from omb_runner.integrations import build_selector_input

        self.paused_run("long-selector")
        plan_id, task_id = "p" * 120, "t" * 120
        selector = build_selector_input(
            {"plan_id": plan_id, "goal": "plan", "project_root": self.root},
            {"task_id": task_id, "goal": "task", "acceptance": ["done"], "required_tools": []})
        self.update_run("long-selector", plan_id=plan_id, task_id=task_id,
                        selector_task_id=selector["task_id"])
        rpc = server_mod.RpcServer(self.config)
        run = self.call(rpc, "get_run", run_id="long-selector")["item"]
        self.assertEqual(run["selector_task_id"], selector["task_id"])
        self.assertEqual(self.call(rpc, "list_runs", project="lagrangian")["items"], [run])
        view = self.reader().get_run("lagrangian", "long-selector")
        proof = events_mod.Evidence("long-selector", view["item"]["pause"]["occurrence"], SHA_A,
                                    NOW, generation="gen-1", project="lagrangian")
        host = ShadowEvaluator(self.reader(), self.store(),
                               events_mod.StaticEvidenceProvider({"long-selector": proof}),
                               time_fn=self.clock.time)
        self.assertTrue(host.observe("lagrangian")[0]["display"])
        self.update_run("long-selector", selector_task_id="/private/example")
        self.assertNotIn("selector_task_id", self.call(rpc, "get_run", run_id="long-selector")["item"])

    def store(self):
        store = events_mod.ShadowStore(self.tmpdir / "shadow.db", time_fn=self.clock.time)
        self.addCleanup(store.close)
        return store

    def call(self, handler, name, **arguments):
        reply = handler.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                "params": {"name": name, "arguments": arguments}})
        return reply["result"]["structuredContent"]

    def test_public_event_scope_and_frozen_runs(self):
        self.paused_run("first")
        self.add_run("second", state="EXECUTING", current_sha=SHA_A)
        self.add_event("second", "MODEL_SELECTED", "EXECUTING")
        self.add_run("private", canonical="/different")
        foreign = self.add_event("private", "INIT", "PLAN_VALIDATED")
        self.add_event("second", "EXECUTING", "BLOCKED")
        handler = server_mod.RpcServer(self.config)
        first = self.call(handler, "list_events", project="lagrangian", limit=1)
        event = first["items"][0]
        self.assertNotIn("seq", event)
        self.assertNotIn("attempt_id", event)
        details = self.call(handler, "get_run", run_id="first")["item"]
        self.assertEqual(details["pause"]["occurrence"], event["event_id"])
        cursor = first["page"]["next_cursor"]
        body = json.loads(base64.urlsafe_b64decode(cursor.split(".")[0] + "==="))
        self.assertNotIn("after", body)
        self.conn.execute("DELETE FROM transition_events WHERE seq=?", (foreign,))
        self.conn.commit()
        resumed = self.call(server_mod.RpcServer(self.config), "list_events",
                            project="lagrangian", after=cursor)
        self.assertEqual(resumed["items"][0]["run_id"], "second")
        self.assertEqual(self.call(handler, "list_events", project="lagrangian", after=1)["error"]["code"],
                         "invalid_params")
        page = self.call(handler, "list_runs", project="lagrangian", limit=1)
        last = "second" if page["items"][0]["run_id"] == "first" else "first"
        expected = self.call(handler, "get_run", run_id=last)["item"]
        self.update_run(last, state="FAILED", current_sha=SHA_B)
        frozen = self.call(handler, "list_runs", project="lagrangian", cursor=page["page"]["next_cursor"])
        self.assertEqual(frozen["items"], [expected])
        replaced = self.tmpdir / "replacement.db"
        with closing(sqlite3.connect(replaced)) as replacement:
            self.conn.backup(replacement)
        replaced.replace(self.db)
        error = self.call(handler, "list_events", project="lagrangian", after=cursor)
        self.assertEqual(error["error"]["code"], "cursor_expired")

    def test_ordinary_page_delayed_proof_and_reversed_ack(self):
        self.add_run("ordinary")
        self.add_event("ordinary", "INIT", "PLAN_VALIDATED")
        for name in ("a", "b"):
            self.paused_run(name)
        reader, store = self.reader(), self.store()
        provider = events_mod.StaticEvidenceProvider()
        evaluator = ShadowEvaluator(reader, store, provider, time_fn=self.clock.time)
        self.assertEqual(evaluator.observe("lagrangian", limit=1), [])
        self.assertEqual(evaluator.observe("lagrangian", limit=1)[0]["reason"], "missing_evidence")
        for name in ("a", "b"):
            item = reader.get_run("lagrangian", name)["item"]
            provider.set(events_mod.Evidence(name, item["pause"]["occurrence"], item["current_sha"], NOW,
                                             generation="gen-1", project="lagrangian"))
        a, b = evaluator.observe("lagrangian", limit=1)
        evaluator.acknowledge(b["display_id"])
        self.assertLess(store.last_acknowledged_cursor("gen-1"), a["occurrence"])
        restarted = ShadowEvaluator(self.reader(), self.store(), provider, time_fn=self.clock.time)
        self.assertEqual([a["display_id"]], [d["display_id"] for d in restarted.observe("lagrangian")])
        restarted.acknowledge(a["display_id"])
        self.assertEqual(store.last_acknowledged_cursor("gen-1"), b["occurrence"])

    def test_protected_spec_must_supply_scope_sha_and_fingerprint_at_refetch(self):
        self.paused_run("spec", reason="spec_change_requires_approval", current_sha=SHA_A,
                        context={"pending_spec_approval": {"fingerprint": FP_F}})
        reader = self.reader()
        view = reader.get_run("lagrangian", "spec")
        proof = events_mod.Evidence("spec", view["item"]["pause"]["occurrence"], SHA_A, NOW, FP_F,
                                    generation="gen-1", project="lagrangian")
        self.assertFalse(events_mod.evaluate_notification(view, proof, now=NOW)["display"])
        self.update_run("spec", context={"pending_spec_approval": {"sha": SHA_A, "fingerprint": FP_F}})
        view = reader.get_run("lagrangian", "spec")
        for fields in ({"project": "other"}, {"generation": "old"}, {"recipient": "other"}):
            self.assertFalse(events_mod.evaluate_notification(view, dataclasses.replace(proof, **fields), now=NOW)["display"])
        store = self.store()
        decision = store.deliver(view, proof, now=NOW)
        display = decision["display_id"]
        store.acknowledge(display, now=NOW)
        with self.assertRaisesRegex(ObserverError, "not_receipted"):
            store.refetch(display, view, now=NOW, evidence=proof)
        store.record_receipt(display, now=NOW)
        self.update_run("spec", context={"pending_spec_approval": {"sha": SHA_A, "fingerprint": FP_G}})
        self.assertEqual(store.refetch(display, reader.get_run("lagrangian", "spec"),
                                       now=NOW, evidence=proof)["state"], "closed")

    def test_stdin_decoder_error_is_isolated_to_one_request(self):
        from io import BytesIO, StringIO
        from unittest.mock import patch
        request = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        output = StringIO()
        with patch("mcp_stdio.decode_json", side_effect=[RecursionError(), request]):
            server_mod.serve(server_mod.RpcServer(self.config), stdin=BytesIO(b"{}\n{}\n"), stdout=output)
        failed, ping = map(json.loads, output.getvalue().splitlines())
        self.assertEqual(failed["error"]["code"], -32700)
        self.assertEqual(ping["result"], {})

    def test_retryable_proof_loss_and_permanent_scope_revocation(self):
        self.paused_run("recover")
        reader, store = self.reader(), self.store()
        item = reader.get_run("lagrangian", "recover")["item"]
        proof = events_mod.Evidence("recover", item["pause"]["occurrence"], item["current_sha"],
                                    NOW, generation="gen-1", project="lagrangian")
        provider = events_mod.StaticEvidenceProvider({"recover": proof})
        evaluator = ShadowEvaluator(reader, store, provider, time_fn=self.clock.time)
        identity = evaluator.observe("lagrangian")[0]["display_id"]
        evaluator.provider = events_mod.StaticEvidenceProvider()
        self.assertFalse(evaluator.observe("lagrangian")[0]["display"])
        evaluator.provider = provider
        self.assertEqual(evaluator.observe("lagrangian")[0]["display_id"], identity)
        evaluator.acknowledge(identity)
        evaluator.record_receipt(identity)
        self.update_run("recover", canonical_repo_root="/outside")
        self.assertEqual(evaluator.refetch(identity, "lagrangian")["state"], "closed")
        self.assertEqual(store.get(identity)["state"], "closed")

    def test_recorded_failures_and_redacted_unverified_count(self):
        self.add_run("attempts", current_sha=SHA_A)
        statuses = ["needs_input", "nonzero_exit", "invalid_output"]
        for i, status in enumerate(statuses, start=1):
            self.add_attempt("attempts", "exec", attempt=i, status=status)
        self.add_attempt("attempts", "verify:spec", result={"verdict": "fail", "checked_sha": SHA_A,
                         "unverified_items": ["검증 대기 경로", "/private/operator/path"]})
        item = self.reader().get_run("lagrangian", "attempts")["item"]
        self.assertEqual([a["status"] for a in item["attempts"][:3]], statuses)
        self.assertEqual(item["verdict"]["unverified_count"], 2)
        self.assertNotIn("/private/operator", json.dumps(item))

    def test_request_id_and_tool_schema_match_runtime(self):
        rpc = server_mod.RpcServer(self.config)
        invalid = rpc.handle({"jsonrpc": "2.0", "id": chr(0xD800), "method": "ping"})
        self.assertIsNone(invalid["id"])
        self.assertEqual(invalid["error"]["code"], -32600)
        self.assertEqual(rpc.handle({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"], {})
        for tool in server_mod.TOOLS:
            limit = tool["inputSchema"]["properties"].get("limit")
            if limit is not None:
                self.assertNotIn("maximum", limit)
                page = self.call(rpc, tool["name"], project="lagrangian", limit=101)
                self.assertEqual(page["page"]["limit"], 100)

    def test_missing_evidence_scope_and_expired_ack(self):
        self.paused_run("expiry")
        view = self.reader().get_run("lagrangian", "expiry")
        item = view["item"]
        evidence = events_mod.Evidence("expiry", item["pause"]["occurrence"], item["current_sha"], NOW)
        self.assertFalse(events_mod.evaluate_notification({**view, "source": {}}, evidence, now=NOW)["display"])
        store = self.store()
        evidence = dataclasses.replace(evidence, generation="gen-1", project="lagrangian")
        display = store.deliver(view, evidence, now=NOW)["display_id"]
        self.assertEqual(store.acknowledge(display, now=NOW + 301)["ack"], "closed")
        self.assertIsNone(store.get(display)["acknowledged_at"])

    def test_second_connection_cannot_reopen_closed_display(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        self.paused_run("concurrent")
        view = self.reader().get_run("lagrangian", "concurrent")
        item = view["item"]
        proof = events_mod.Evidence("concurrent", item["pause"]["occurrence"], item["current_sha"],
                                    NOW, generation="gen-1", project="lagrangian")
        store = self.store()
        display = store.deliver(view, proof, now=NOW)["display_id"]
        started = Event()
        release = Event()
        def acknowledge():
            with events_mod.ShadowStore(store.path) as other:
                started.set()
                release.wait(2)
                return other.acknowledge(display, now=NOW)
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(acknowledge)
            self.assertTrue(started.wait(2))
            store._conn.execute("BEGIN IMMEDIATE")
            try:
                store._close(display, "superseded", NOW)
                release.set()
                store._conn.commit()
            finally:
                store._conn.rollback()
            self.assertEqual(job.result(timeout=3)["ack"], "closed")
        self.assertIsNone(store.get(display)["acknowledged_at"])

    def test_verifier_substeps_and_explicit_gap_recovery(self):
        self.add_run("review", state="DONE", current_sha=SHA_A)
        steps = ["verify:code-reviewer:finder1", "verify:code-reviewer:synth",
                 "verify:docs-auditor:egm:codebase-details"]
        for step in steps:
            self.add_attempt("review", step)
        marker = self.add_event("review", "GATING", "DONE")
        reader, store = self.reader(), self.store()
        item = reader.get_run("lagrangian", "review")["item"]
        self.assertEqual([a["step_name"] for a in item["attempts"]], steps)
        observer = ShadowEvaluator(reader, store, events_mod.StaticEvidenceProvider(), time_fn=self.clock.time)
        observer.observe("lagrangian")
        record, = store.rows_for_run("review")
        self.assertEqual(record["resolution"], "historical")
        self.assertIsNone(record["candidate_sha"])
        self.conn.execute("DELETE FROM transition_events WHERE seq=?", (marker,))
        self.conn.commit()
        with self.assertRaisesRegex(ObserverError, "cursor_expired"):
            observer.observe("lagrangian")
        self.assertEqual(observer.resnapshot("lagrangian")["items"][0]["run_id"], "review")
        self.assertEqual(observer.observe("lagrangian"), [])
        self.assertEqual(store.rows_for_run("review"), [record])

    def test_scoped_backlog_gap_away_from_cursor(self):
        self.add_run("run")
        seqs = [self.add_event("run", "INIT", "PLAN_VALIDATED") for _ in range(5)]
        first = self.reader().list_events("lagrangian", limit=1)
        self.conn.execute("DELETE FROM transition_events WHERE seq=?", (seqs[2],))
        self.conn.commit()
        self.add_event("run", "PLAN_VALIDATED", "MODEL_SELECTED")
        with self.assertRaisesRegex(ObserverError, "cursor_expired"):
            self.reader().list_events("lagrangian", after=first["page"]["next_cursor"])

    def test_malformed_verdict_does_not_hide_other_runs(self):
        self.add_run("good")
        self.add_run("bad", state="DONE", context={"verification_results": {"spec": {"verdict": []}}})
        self.add_attempt("bad", "verify:spec", status="invalid_output", result={"verdict": []})
        items = self.reader().list_runs("lagrangian")["items"]
        self.assertEqual({r["run_id"] for r in items}, {"good", "bad"})
        bad = next(r for r in items if r["run_id"] == "bad")
        self.assertIsNone(bad["verdict"])
        self.assertEqual(bad["coverage"]["missing_verdicts"], ["spec"])

    def test_source_replacement_preserves_historical_resolution(self):
        store = self.store()
        store.record_history("old", "lagrangian", "historic", 3, "Supervisor", NOW)
        before = store.rows_for_run("historic")
        store.replace_source("new", now=NOW + 1)
        self.assertEqual(store.rows_for_run("historic"), before)

    def test_frame_requires_unique_keys_finite_json_and_delimiter(self):
        from io import BytesIO, StringIO
        chunks = [b'{"jsonrpc":"2.0","id":1,"method":"ping","n":NaN}\n',
                  b'{"jsonrpc":"2.0","id":2,"method":"ping","method":"ping"}\n',
                  b'{"jsonrpc":"2.0","id":3,"method":"ping"}']
        output = StringIO()
        server_mod.serve(server_mod.RpcServer(self.config), stdin=BytesIO(b"".join(chunks)), stdout=output)
        self.assertEqual([json.loads(line)["error"]["code"] for line in output.getvalue().splitlines()],
                         [-32700, -32700, -32700])

    def test_observe_revokes_scope_and_retires_previous_generation(self):
        self.paused_run("active")
        self.add_run("anchor")
        self.add_event("anchor", "INIT", "PLAN_VALIDATED")
        reader, store = self.reader(), self.store()
        item = reader.get_run("lagrangian", "active")["item"]
        proof = events_mod.Evidence("active", item["pause"]["occurrence"], item["current_sha"], NOW,
                                    generation="gen-1", project="lagrangian")
        provider = events_mod.StaticEvidenceProvider({"active": proof})
        old = ShadowEvaluator(reader, store, provider, time_fn=self.clock.time)
        display = old.observe("lagrangian")[0]["display_id"]
        self.update_run("active", canonical_repo_root="/outside")
        old.observe("lagrangian")
        self.assertEqual(store.get(display)["close_reason"], "not_found")
        self.assertEqual(store.acknowledge(display)["ack"], "closed")
        self.update_run("active", canonical_repo_root=self.root)
        self.paused_run("second")
        item = reader.get_run("lagrangian", "second")["item"]
        proof = dataclasses.replace(proof, run_id="second", occurrence=item["pause"]["occurrence"])
        provider.set(proof)
        display = old.observe("lagrangian")[0]["display_id"]
        config = dataclasses.replace(self.config, source_generation="gen-2")
        new = ShadowEvaluator(self.reader(config=config), store, provider, time_fn=self.clock.time)
        new.observe("lagrangian")
        self.assertEqual(store.get(display)["close_reason"], "source_replaced")
        with self.assertRaisesRegex(ObserverError, "not_found"):
            new.record_receipt(display)
        with self.assertRaisesRegex(ObserverError, "cursor_expired"):
            old.observe("lagrangian")

    def test_replaced_file_invalidates_every_milestone(self):
        self.paused_run("replaced")
        reader, store = self.reader(), self.store()
        item = reader.get_run("lagrangian", "replaced")["item"]
        proof = events_mod.Evidence("replaced", item["pause"]["occurrence"], item["current_sha"], NOW,
                                    generation="gen-1", project="lagrangian")
        host = ShadowEvaluator(reader, store, events_mod.StaticEvidenceProvider({"replaced": proof}),
                               time_fn=self.clock.time)
        display = host.observe("lagrangian")[0]["display_id"]
        replacement = self.tmpdir / "clone.db"
        with closing(sqlite3.connect(replacement)) as conn:
            self.conn.backup(conn)
        replacement.replace(self.db)
        for call in (lambda: host.acknowledge(display), lambda: host.record_receipt(display),
                     lambda: host.refetch(display, "lagrangian"), lambda: host.observe("lagrangian")):
            with self.assertRaisesRegex(ObserverError, "cursor_expired"):
                call()
        self.assertEqual(store.get(display)["close_reason"], "source_replaced")

    def test_single_file_revmux_embeds_identical_wire_policy(self):
        import ast
        from test_observer import REPO_ROOT
        names = {"reject_constant", "unique_object", "decode_json", "request_frames"}
        def definitions(path):
            return {node.name: ast.dump(node) for node in ast.parse(path.read_text()).body
                    if isinstance(node, ast.FunctionDef) and node.name in names}
        shared = definitions(REPO_ROOT / "runner-observer-mcp/mcp_stdio.py")
        self.assertEqual(set(shared), names)
        self.assertEqual(shared, definitions(REPO_ROOT / "revmux-results-mcp/server.py"))

    def test_empty_trusted_integer_poll_preserves_position(self):
        self.add_run("run")
        seq = self.add_event("run", "INIT", "PLAN_VALIDATED")
        reader = self.reader()
        cursor = reader.list_events("lagrangian", after=seq)["page"]["next_cursor"]
        self.assertEqual(reader.list_events("lagrangian", after=cursor)["items"], [])

    def test_new_occurrence_invalidates_old_before_new_proof(self):
        self.paused_run("moving")
        view = self.reader().get_run("lagrangian", "moving")
        item = view["item"]
        proof = events_mod.Evidence("moving", item["pause"]["occurrence"], item["current_sha"], NOW,
                                    generation="gen-1", project="lagrangian")
        store = self.store()
        display = store.deliver(view, proof)["display_id"]
        self.add_event("moving", "PAUSED_APPROVAL", "VERIFYING")
        self.add_event("moving", "VERIFYING", "PAUSED_APPROVAL")
        self.assertFalse(store.deliver(self.reader().get_run("lagrangian", "moving"), None)["display"])
        self.assertEqual(store.acknowledge(display)["ack"], "closed")

    def test_expired_unacknowledged_lease_can_retry_but_ack_stays_deduped(self):
        self.paused_run("lease")
        reader, store = self.reader(), self.store()
        item = reader.get_run("lagrangian", "lease")["item"]
        proof = events_mod.Evidence("lease", item["pause"]["occurrence"], item["current_sha"], NOW,
                                    generation="gen-1", project="lagrangian")
        provider = events_mod.StaticEvidenceProvider({"lease": proof})
        observer = ShadowEvaluator(reader, store, provider, time_fn=self.clock.time)
        old = observer.observe("lagrangian")[0]["display_id"]
        self.clock.now += 901
        provider.set(dataclasses.replace(proof, observed_at=self.clock.now))
        fresh = observer.observe("lagrangian")[0]["display_id"]
        self.assertNotEqual(fresh, old)
        self.assertEqual(store.acknowledge(old)["ack"], "closed")
        self.assertEqual(observer.acknowledge(fresh)["ack"], "recorded")
        self.assertEqual(observer.observe("lagrangian"), [])
        provider.set(dataclasses.replace(proof, candidate_sha=SHA_B, observed_at=self.clock.now))
        observer.observe("lagrangian")
        self.assertEqual(store.get(fresh)["state"], "closed")
        self.assertIsNotNone(store.get(fresh)["acknowledged_at"])

    def test_refetch_retries_missing_and_stale_proof_without_losing_receipt(self):
        self.paused_run("retry")
        reader, store = self.reader(), self.store()
        item = reader.get_run("lagrangian", "retry")["item"]
        proof = events_mod.Evidence("retry", item["pause"]["occurrence"], item["current_sha"], NOW,
                                    generation="gen-1", project="lagrangian")
        provider = events_mod.StaticEvidenceProvider({"retry": proof})
        host = ShadowEvaluator(reader, store, provider, time_fn=self.clock.time)
        display = host.observe("lagrangian")[0]["display_id"]
        host.acknowledge(display)
        host.record_receipt(display)
        for temporary in (None, dataclasses.replace(proof, observed_at=NOW-121),
                          dataclasses.replace(proof, observed_at=NOW+1)):
            host.provider = events_mod.StaticEvidenceProvider({"retry": temporary})
            self.assertEqual(host.refetch(display, "lagrangian")["error"], "evidence_unavailable")
            self.assertIsNone(store.get(display)["refetched_at"])
            self.assertEqual(store.get(display)["state"], "receipted")
        host.provider = provider
        self.assertEqual(host.refetch(display, "lagrangian")["state"], "refetched")

    def test_nested_attempt_cannot_override_final_role_verdict(self):
        self.add_run("parent", current_sha=SHA_A)
        self.add_attempt("parent", "verify:code-tester:isolated", result={"verdict": "pass"})
        self.assertIsNone(self.reader().get_run("lagrangian", "parent")["item"]["verdict"])
        self.update_run("parent", context={"verification_results":
                        {"code-tester": {"verdict": "fail", "checked_sha": SHA_A}}})
        verdict = self.reader().get_run("lagrangian", "parent")["item"]["verdict"]
        self.assertEqual((verdict["verdict"], verdict["checked_sha"]), ("fail", SHA_A))

    def test_malformed_owner_pid_is_isolated(self):
        self.add_run("good")
        self.add_run("bad", state="EXECUTING", owner_pid=2**40)
        self.assertEqual([v["run_id"] for v in self.reader().list_runs("lagrangian")["items"]], ["good"])

    def test_typed_wire_and_evidence_fields(self):
        rpc = server_mod.RpcServer(self.config)
        for value in ([], {}, True, None):
            err = rpc.handle({"jsonrpc": "2.0", "id": 7, "method": "initialize",
                              "params": {"protocolVersion": value}})
            self.assertEqual((err["id"], err["error"]["code"]), (7, -32602))
        for name, key in (("list_runs", "cursor"), ("list_events", "after")):
            result = self.call(rpc, name, project="lagrangian", **{key: "e30.한글"})
            self.assertEqual(result["error"]["code"], "cursor_expired")
        self.paused_run("types")
        view = self.reader().get_run("lagrangian", "types")
        item = view["item"]
        for invalid in (True, float(item["pause"]["occurrence"])):
            proof = events_mod.Evidence("types", invalid, item["current_sha"], NOW,
                                        generation="gen-1", project="lagrangian")
            self.assertFalse(events_mod.evaluate_notification(view, proof, now=NOW)["display"])

    def test_invalid_ids_are_not_echoed_for_malformed_methods(self):
        rpc = server_mod.RpcServer(self.config)
        for ident in (True, {}, [], None):
            result = rpc.handle({"jsonrpc": "2.0", "id": ident, "method": 3})
            self.assertEqual((result["id"], result["error"]["code"]), (None, -32600))
        self.assertEqual(rpc.handle({"jsonrpc": "2.0", "id": 2})["id"], 2)

    def test_pending_spec_change_revokes_display_even_without_replacement_proof(self):
        self.paused_run("spec", reason="spec_change_requires_approval", current_sha=SHA_A,
                        context={"pending_spec_approval": {"sha": SHA_A, "fingerprint": FP_F}})
        reader, store = self.reader(), self.store()
        item = reader.get_run("lagrangian", "spec")["item"]
        proof = events_mod.Evidence("spec", item["pause"]["occurrence"], SHA_A, NOW, FP_F,
                                    generation="gen-1", project="lagrangian")
        provider = events_mod.StaticEvidenceProvider({"spec": proof})
        host = ShadowEvaluator(reader, store, provider, time_fn=self.clock.time)
        display = host.observe("lagrangian")[0]["display_id"]
        self.update_run("spec", context={"pending_spec_approval": {"sha": SHA_A, "fingerprint": FP_G}})
        host.provider = events_mod.StaticEvidenceProvider()
        host.observe("lagrangian")
        self.assertEqual(store.get(display)["close_reason"], "evidence_changed")
        self.update_run("spec", context={"pending_spec_approval": {"sha": SHA_A, "fingerprint": FP_F}})
        host.provider = provider
        self.assertFalse(host.observe("lagrangian")[0]["display"])
