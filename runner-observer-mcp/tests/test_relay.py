"""Offline MCP Events contract with synthetic records and an independent verifier."""
import base64
import hmac
import io
import json
import secrets
from unittest.mock import patch

from test_observer import ObserverTestBase, NOW, server_mod
from approval_relay import Gateway, Relay, TTL, NAME, encode
from dispatch import dispatch
from relay_client import MacPublisher, matches_current_wait


class MemoryVault:
    def __init__(self):
        self.values = {}

    def seal(self, sid, data):
        ref = secrets.token_bytes(32)
        self.values[sid, ref] = data
        return ref

    def open(self, sid, ref):
        return self.values[sid, ref]


class RelayTests(ObserverTestBase):
    def test_notifications_do_not_dispatch_or_reply(self):
        for method in ("notifications/cancelled", "unknown", "events/subscribe"):
            message = dict(jsonrpc="2.0", method=method, params={})
            self.assertEqual(self.call("/mcp", encode(message), "supervisor"), (202, None))

    def test_invalid_rpc_params_preserve_request_id(self):
        reply = self.mcp("events/list", 123)
        self.assertEqual(reply["id"], 1)
        self.assertEqual(reply["error"]["code"], -32602)

    def setUp(self):
        super().setUp()
        sockets = patch("socket.socket", side_effect=AssertionError("network forbidden"))
        sockets.start()
        self.addCleanup(sockets.stop)
        self.vault = MemoryVault()
        self.key = secrets.token_bytes(32)
        self.url = "https://callback.example/" + secrets.token_hex(16)
        self.events = []
        self.lookups = []
        self.status = 202
        self.challenge_ok = True
        self.enabled = {"supervisor", "mac-runner"}
        self.credentials = {role: secrets.token_urlsafe(32) for role in self.enabled}
        self.reader_host = self.reader()
        self.rpc = server_mod.RpcServer(self.config, reader=self.reader_host)
        self.restart()
        self.publisher = MacPublisher(self.reader_host, self.publish, self.clock.time)

    def restart(self):
        relay = Relay(self.tmpdir / "relay.db", self.vault, "callback.example",
                         self.callback, self.enabled.__contains__, self.clock.time)

        self.app = Gateway(relay, self.verify)

    def verify(self, env):
        auth = env.get("HTTP_AUTHORIZATION", "")
        for role, token in self.credentials.items():
            if hmac.compare_digest(auth, "Bearer " + token):
                return role
        return None

    def callback(self, host, url, raw, headers):
        self.assertTrue(url == self.url and host == "callback.example")
        mid = headers["webhook-id"]
        signed = f"{mid}.{headers['webhook-timestamp']}.".encode() + raw
        signature = base64.b64encode(hmac.digest(self.key, signed, "sha256")).decode()
        self.assertTrue(hmac.compare_digest("v1," + signature, headers["webhook-signature"]))
        body = json.loads(raw)
        if body.get("type") == "verification":
            return 200, encode({"challenge": body["challenge"] if self.challenge_ok else "bad"})
        self.assertEqual(body["eventId"], mid)
        self.assertEqual(body["name"], NAME)
        self.assertEqual(set(body["data"]), {"run_id", "occurrence"})
        self.events.append(body)
        return self.status, b""

    def call(self, path, raw, identity=None, at=NOW, scheme="https"):
        result = []
        env = {"PATH_INFO": path, "wsgi.url_scheme": scheme, "REQUEST_METHOD": "POST",
               "CONTENT_TYPE": "application/json", "CONTENT_LENGTH": str(len(raw)),
               "HTTP_X_RUNNER_OCCURRED": str(at), "wsgi.input": io.BytesIO(raw),
               "HTTP_RELAY_IDENTITY": "supervisor", "relay.identity": "supervisor"}
        if identity:
            env["HTTP_AUTHORIZATION"] = "Bearer " + self.credentials.get(identity, "invalid")
        response = self.app(env, lambda status, headers: result.append(int(status[:3])))
        return result[0], json.loads(response[0]) if response else None

    def mcp(self, method, params=None):
        code, reply = self.call("/mcp", encode({"jsonrpc": "2.0", "id": 1,
                                "method": method, "params": params or {}}), "supervisor")
        self.assertEqual(code, 200)
        return reply

    def params(self):
        return {"name": NAME, "arguments": {"project": "lagrangian"},
                "delivery": {"mode": "webhook", "url": self.url,
                             "secret": "whsec_" + base64.b64encode(self.key).decode()}}

    def test_invalid_unsubscribe_preserves_subscription(self):
        sid = self.subscribe()
        params = self.params()
        for extra in ({"ttlMs": 0}, {"cursor": "unsupported"}, {"unknown": True},
                      {"delivery": dict(params["delivery"], extra=True)}, {"_meta": False}):
            with self.subTest(extra=list(extra)):
                reply = self.mcp("events/unsubscribe", dict(params, **extra))
                self.assertEqual(reply["error"]["code"], -32602)
                self.assertEqual(self.subscribe(), sid)
        self.assertEqual(self.mcp("events/unsubscribe", dict(params, _meta={}))["result"], {})

    def subscribe(self):
        return self.mcp("events/subscribe", self.params())["result"]["id"]

    def publish(self, raw, headers):
        return self.call("/ingest", raw, "mac-runner", headers["X-Runner-Occurred"])[0]

    def scan(self):
        dispatch(self.reader_host, (self.publisher,))

    def get_run(self, run_id):
        self.lookups.append(run_id)
        reply = self.rpc.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                 "params": {"name": "get_run", "arguments": {"run_id": run_id}}})
        return reply["result"]["structuredContent"]

    def test_one_signed_delivery_and_private_refetch(self):
        self.assertIn("events", self.mcp("initialize")["result"]["capabilities"])
        self.assertEqual([e["name"] for e in self.mcp("events/list")["result"]["events"]], [NAME])
        self.assertEqual(self.subscribe(), self.subscribe())
        self.paused_run("synthetic", updated_at=NOW)
        self.scan()
        self.restart()
        self.scan()
        self.assertEqual(len(self.events), 1)
        self.assertTrue(matches_current_wait(self.events[0], self.get_run, self.clock.time))
        self.assertEqual(self.lookups, ["synthetic"])
        self.update_run("synthetic", state="CANCELLED")
        self.assertFalse(matches_current_wait(self.events[0], self.get_run, self.clock.time))
        disk = (self.tmpdir / "relay.db").read_bytes()
        self.assertFalse(self.url.encode() in disk or base64.b64encode(self.key) in disk)

    def test_unauthenticated_cross_role_and_wrong_scope(self):
        for path, wrong in [("/mcp", "mac-runner"), ("/ingest", "supervisor")]:
            for principal in (None, wrong, "muse"):
                self.assertEqual(self.call(path, b"{}", principal)[0], 403)
        for override in [{"arguments": {"project": "other"}}, {"name": "runner.done"}]:
            self.assertEqual(self.mcp("events/subscribe", self.params() | override)["error"]["code"], -32602)
        for operation in ("approve", "resume", "merge", "get_run"):
            reply = self.mcp("tools/call", {"name": operation})
            self.assertEqual(reply["error"]["code"], -32601)
        self.assertEqual(self.call("/ingest", encode({"run_id":"run","occurrence":"a"*43,
                                                      "extra":"forbidden"}), "mac-runner")[0], 400)

    def test_reject_expired_and_future_and_revoked(self):
        self.subscribe()
        body = encode({"run_id": "test", "occurrence": "a" * 43})
        for at in (NOW - TTL, NOW + 1):
            self.assertEqual(self.call("/ingest", body, "mac-runner", at)[0], 204)
        self.enabled.remove("supervisor")
        self.call("/ingest", body, "mac-runner")
        self.assertFalse(self.events)

    def test_unsubscribe_stops_delivery(self):
        self.subscribe()
        params = self.params()
        del params["delivery"]["secret"]
        for _ in range(2):
            self.assertEqual(self.mcp("events/unsubscribe", params)["result"], {})
        self.paused_run("later", updated_at=NOW)
        self.scan()
        self.assertFalse(self.events)

    def test_failed_challenge_and_subscription_timeout(self):
        self.challenge_ok = False
        self.assertEqual(self.mcp("events/subscribe", self.params())["error"]["code"], -32015)
        self.paused_run("waiting", updated_at=NOW)
        self.scan()
        self.challenge_ok = True
        self.mcp("events/subscribe", self.params() | {"ttlMs": 1000})
        self.clock.now += 1
        self.scan()
        self.assertFalse(self.events)

    def test_retry_same_identity_and_stop_after_ack(self):
        self.subscribe()
        self.paused_run("retry", updated_at=NOW)
        self.status = 503
        self.scan()
        self.scan()
        self.assertEqual(len(self.events), 1)
        self.status = 200
        self.clock.now += 5
        self.scan()
        self.scan()
        self.assertEqual(len(self.events), 2)
        self.assertEqual(self.events[0], self.events[1])

    def test_https_and_single_recipient(self):
        self.assertEqual(self.call("/mcp", b"{}", "supervisor", scheme="http")[0], 403)
        self.subscribe()
        for url in (self.url + "/different", "https://other.example/test"):
            params = self.params()
            params["delivery"]["url"] = url
            self.assertEqual(self.mcp("events/subscribe", params)["error"]["code"], -32602)
        self.assertEqual(self.mcp("tools/list")["result"]["tools"], [])

    def test_unsubscribe_during_backoff(self):
        self.subscribe()
        self.paused_run("pending", updated_at=NOW)
        self.status = 503
        self.scan()
        self.assertEqual(len(self.events), 1)
        self.mcp("events/unsubscribe", self.params())
        self.clock.now += 5
        self.scan()
        self.assertEqual(len(self.events), 1)

    def test_superseded_transition_or_changed_sha(self):
        self.subscribe()
        self.paused_run("original", updated_at=NOW)
        self.scan()
        event = self.events[0]
        for field in ("occurrence", "candidate_sha"):
            view = self.get_run("original")
            item = view["item"]
            if field == "occurrence":
                item["pause"][field] = "b" * 43
            else:
                item[field] = "b" * 40
            self.assertFalse(matches_current_wait(event, lambda _: view, self.clock.time))
        self.clock.now += TTL
        self.assertFalse(matches_current_wait(event, self.get_run, self.clock.time))
        self.assertEqual(len(self.lookups), 2)
