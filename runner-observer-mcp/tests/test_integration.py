"""Integration regressions at the public MCP and durable consumer boundaries."""
from contextlib import closing
import base64
import sqlite3
import dataclasses
import json

from test_observer import (
    ObserverTestBase, ObserverError, NOW, SHA_A, SHA_B, FP_F, FP_G,
    ShadowEvaluator, events_mod, server_mod,
)


class IntegrationTests(ObserverTestBase):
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
        with patch.object(server_mod.json, "loads", side_effect=[RecursionError(), request]):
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
