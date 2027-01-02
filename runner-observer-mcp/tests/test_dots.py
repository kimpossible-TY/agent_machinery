"""Exercise the actual WSGI endpoint and durable worker with a fake HTTPS peer."""
import base64
import hmac
import io
import json
import socket
from unittest.mock import Mock, patch

from test_observer import ObserverTestBase, SHA_A, SHA_B, NOW
from dispatch import dispatch
from dots_gateway import Dots, NAME
from dots_webhook import PublicHTTPS


class DotsTests(ObserverTestBase):
    def test_unreachable_first_address_uses_next_validated_address(self):
        answers = [(socket.AF_INET6, 1, 6, "", ("2606:4700:4700::1111", 443, 0, 0)),
                   (socket.AF_INET, 1, 6, "", ("1.1.1.1", 443))]
        v6, v4 = Mock(), Mock()
        v6.connect.side_effect = OSError("no route")
        client = PublicHTTPS("dots.example", timeout=4)
        with patch("socket.getaddrinfo", return_value=answers), \
                patch("socket.socket", side_effect=[v6, v4]), \
                patch.object(client._context, "wrap_socket") as wrap:
            client.connect()
            v6.close.assert_called_once()
            v4.connect.assert_called_once_with(answers[1][-1])
            wrap.assert_called_once_with(v4, server_hostname=client.host)
            self.assertIs(client.sock, wrap.return_value)

    def test_connection_timeout_is_shared_by_all_resolved_addresses(self):
        answers = [(socket.AF_INET, 1, 6, "", (ip, 443)) for ip in ("1.1.1.1", "1.0.0.1")]
        first = Mock()
        first.connect.side_effect = TimeoutError
        client = PublicHTTPS("dots.example", timeout=4)
        with patch("socket.getaddrinfo", return_value=answers), \
                patch("socket.socket", return_value=first) as connect, \
                patch("dots_webhook.time.monotonic", side_effect=[0, 0, 0, 5]):
            with self.assertRaises(TimeoutError):
                client.connect()
            connect.assert_called_once()
            first.close.assert_called_once()

    def test_invalid_rpc_params_preserve_request_id(self):
        reply = self.request("events/list", 123)
        self.assertEqual(reply["id"], 5)
        self.assertEqual(reply["error"]["code"], -32602)

    def setUp(self):
        super().setUp()
        self.enabled = True
        self.sent = []
        self.status = 202
        self.echo = True
        self.app = self.restart()
        self.params = {"name": NAME, "arguments": {"project": "lagrangian"},
                       "delivery": {"mode": "webhook", "url": "https://dots.example/subscription",
                                    "secret": "whsec_" + base64.b64encode(b"x" * 32).decode()}}

    def restart(self):
        return Dots(self.reader(), self.tmpdir / "state", "supervisor-dot", "dots.example",
                    lambda owner: self.enabled, send=self.send, clock=self.clock.time)

    def send(self, host, url, raw, headers):
        body = json.loads(raw)
        self.sent.append((body, raw, headers))
        if body.get("type") == "verification":
            return 200, json.dumps({"challenge": body["challenge"] if self.echo else "wrong"}).encode()
        return self.status, b""

    def request(self, method, params=None, subject="supervisor-dot", status="200 OK"):
        raw = json.dumps({"jsonrpc": "2.0", "id": 5, "method": method, "params": params or {}}).encode()
        env = {"wsgi.url_scheme": "https", "REQUEST_METHOD": "POST", "CONTENT_TYPE": "application/json", "REMOTE_USER": subject,
               "CONTENT_LENGTH": str(len(raw)), "wsgi.input": io.BytesIO(raw)}
        reply = self.app(env, lambda code, headers: self.assertEqual(code, status))
        return json.loads(reply[0]) if reply else None

    def test_invalid_unsubscribe_preserves_subscription(self):
        sid = self.subscribe()
        params = self.params
        for extra in ({"ttlMs": 0}, {"cursor": "unsupported"}, {"unknown": True},
                      {"delivery": dict(params["delivery"], extra=True)}, {"_meta": False}):
            with self.subTest(extra=list(extra)):
                reply = self.request("events/unsubscribe", dict(params, **extra))
                self.assertEqual(reply["error"]["code"], -32602)
                self.assertEqual(self.subscribe(), sid)
        self.assertEqual(self.request("events/unsubscribe", dict(params, _meta={}))["result"], {})

    def subscribe(self):
        return self.request("events/subscribe", self.params)["result"]["id"]

    def test_scope_wire_and_restart(self):
        self.request("events/list", subject="Muse", status="403 Forbidden")
        info = self.request("initialize", {"protocolVersion": "2025-06-18"})
        self.assertIn("events", info["result"]["capabilities"])
        self.assertEqual(self.request("events/list")["result"]["events"][0]["name"], NAME)
        self.assertEqual(self.subscribe(), self.subscribe())
        self.assertEqual(len(self.sent), 1)
        self.paused_run("run")
        self.paused_run("foreign")
        self.update_run("foreign", canonical_repo_root="/elsewhere")
        self.paused_run("spec", reason="spec_change_requires_approval",
                        context={"pending_spec_approval": {"sha": SHA_B, "fingerprint": "f" * 64}})
        self.paused_run("quota", state="PAUSED_QUOTA", reason="quota_exhausted")
        self.restart().tick()
        self.app.tick()
        self.assertEqual(len(self.sent), 2)
        body, raw, headers = self.sent[-1]
        item = self.request("tools/call", {"name": "get_run", "arguments": {"run_id": "run"}})
        occurrence = item["result"]["structuredContent"]["item"]["pause"]["occurrence"]
        self.assertEqual(body["data"], {"run_id": "run", "project": "lagrangian", "occurrence": occurrence})
        self.assertNotIn(SHA_A.encode(), raw)
        self.assertEqual(headers["webhook-id"], body["eventId"])
        signed = f"{body['eventId']}.{NOW}.".encode() + raw
        expected = base64.b64encode(hmac.digest(b"x" * 32, signed, "sha256")).decode()
        self.assertEqual(headers["webhook-signature"], "v1," + expected)

    def test_future_event_waits_without_consuming_delivery(self):
        self.subscribe()
        self.paused_run("future", updated_at=NOW + 5)
        self.app.tick()
        self.assertEqual(len(self.sent), 1)
        self.clock.now += 5
        self.app.tick()
        self.app.tick()
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[-1][0]["data"]["run_id"], "future")

    def test_retry_rotation_and_unsubscribe(self):
        self.paused_run("retry")
        sid = self.subscribe()
        self.status = 503
        self.app.tick()
        first = self.sent[-1]
        self.app.tick()
        self.assertEqual(len(self.sent), 2)
        self.params["delivery"]["secret"] = "whsec_" + base64.b64encode(b"y" * 32).decode()
        self.assertEqual(self.subscribe(), sid)
        self.clock.now += 5
        self.restart().tick()
        self.assertEqual(first[1], self.sent[-1][1])
        self.assertEqual(len(self.sent[-1][2]["webhook-signature"].split()), 2)
        del self.params["delivery"]["secret"]
        for _ in range(2):
            self.assertEqual(self.request("events/unsubscribe", self.params)["result"], {})
        self.clock.now += 30
        self.app.tick()
        self.assertEqual(len(self.sent), 4)

    def test_expiry_revocation_and_cancellation(self):
        self.params["ttlMs"] = 20000
        self.subscribe()
        self.paused_run("gone")
        self.status = 429
        self.app.tick()
        self.clock.now += 6
        self.update_run("gone", state="CANCELLED")
        self.app.tick()
        self.paused_run("new")
        self.enabled = False
        self.app.tick()
        self.request("events/list", status="403 Forbidden")
        self.clock.now += 15
        self.enabled = True
        self.app.tick()
        self.assertEqual(len(self.sent), 2)

    def test_callback_validation_and_proof(self):
        for url in ("http://dots.example/a", "https://dots.example@private/a", "https://other.example/a"):
            self.params["delivery"]["url"] = url
            self.assertEqual(self.request("events/subscribe", self.params)["error"]["code"], -32602)
        self.assertFalse(self.sent)
        self.params["delivery"]["url"] = "https://dots.example/a"
        self.echo = False
        self.assertEqual(self.request("events/subscribe", self.params)["error"]["code"], -32015)
        self.paused_run("held")
        self.app.tick()
        self.assertEqual(len(self.sent), 1)
        with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, 1, 6, "", ("127.0.0.1", 443))]), \
                patch("socket.socket") as connect:
            with self.assertRaises(OSError):
                PublicHTTPS("dots.example").connect()
            connect.assert_not_called()

    def test_receiver_contract_and_terminal_failure(self):
        self.subscribe()
        self.paused_run("one")
        self.status = 413
        self.app.tick()
        self.clock.now += 60
        self.app.tick()
        self.assertEqual(len(self.sent), 2)
        captured = []

        class LocalRecorder:
            def deliver(self, hint):
                captured.append(hint)

        dispatch(self.reader(), (LocalRecorder(),))
        self.assertEqual(captured[0].run_id, "one")
        self.assertEqual(len(self.sent), 2)

    def test_gone_disables_subscription_and_new_pause_has_distinct_identity(self):
        self.subscribe()
        self.paused_run("again")
        self.app.tick()
        first = self.sent[-1][0]["eventId"]
        self.add_event("again", "PAUSED_APPROVAL", "PAUSED_APPROVAL")
        self.status = 410
        self.app.tick()
        self.assertNotEqual(self.sent[-1][0]["eventId"], first)
        self.paused_run("next")
        self.restart().tick()
        self.assertEqual(len(self.sent), 3)

    def test_offline_and_parallel_workers(self):
        from concurrent.futures import ThreadPoolExecutor
        self.subscribe()
        self.paused_run("offline")
        workers = [self.restart(), self.restart()]
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda app: app.tick(), workers))
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[-1][0]["data"]["run_id"], "offline")

    def test_worker_source_binding_and_invalid_secret(self):
        import dataclasses
        self.params["delivery"]["secret"] = "whsec_YQ=="
        self.assertEqual(self.request("events/subscribe", self.params)["error"]["code"], -32602)
        self.assertFalse(self.sent)
        changed = self.reader(config=dataclasses.replace(self.config, source_generation="other"))
        with self.assertRaises(ValueError):
            Dots(changed, self.tmpdir / "state", "supervisor-dot", "dots.example",
                 lambda owner: True, send=self.send, clock=self.clock.time)

    def test_tailnet_requires_matching_source_and_private_key(self):
        from dots_local import authorized
        key = b"a" * 64
        headers = [(b"host", b"mac.example"), (b"x-forwarded-proto", b"https"),
                   (b"x-forwarded-for", b"100.64.0.1"), (b"authorization", b"Bearer " + key)]
        scope = {"client": ("127.0.0.1", 1234), "path": "/", "headers": headers}
        self.assertTrue(authorized(scope, "mac.example", {b"100.64.0.1"}, key))
        self.assertFalse(authorized(scope, "mac.example", {b"100.64.0.2"}, key))
        self.assertFalse(authorized(scope, "mac.example", {b"100.64.0.1"}, b"b" * 64))
        for invalid in (headers[:-1], headers + [headers[2]], headers + [(b"origin", b"https://other")]):
            self.assertFalse(authorized(dict(scope, headers=invalid), "mac.example", {b"100.64.0.1"}, key))

    def test_callback_domain_policy(self):
        self.app.host = "openai-callbacks"
        self.assertEqual(self.app.destination("https://example.chatgpt.com/a"), "example.chatgpt.com")
        for url in ["https://chatgpt.com.example/a", "https://evilopenai.com/a", "http://openai.com/a"]:
            with self.assertRaises(ValueError):
                self.app.destination(url)

    def test_local_rejects_revocation_before_and_after_upload(self):
        import asyncio
        from unittest.mock import AsyncMock
        from dots_local import Local

        local = Local.__new__(Local)
        local.host = "dots.example"
        local.sources = {b"local"}
        local.endpoint = self.app
        local.serial = asyncio.Lock()
        local.key_path = self.tmpdir / "key"
        key = b"x" * 43
        local.key_path.write_bytes(key)
        scope = {"type": "http", "path": "/", "method": "POST", "client": ("127.0.0.1", 1),
                 "headers": [(b"host", b"dots.example"), (b"x-forwarded-proto", b"https"),
                             (b"x-forwarded-for", b"local"), (b"authorization", b"Bearer " + key),
                             (b"content-type", b"Application/JSON ; charset=utf-8")]}

        def invoke(receive):
            send = AsyncMock()
            asyncio.run(local(scope, receive, send))
            return send.await_args_list[0].args[0]["status"]

        receive = AsyncMock()
        self.enabled = False
        self.assertEqual(invoke(receive), 403)
        self.enabled = True
        scope["headers"].append((b"content-length", b"999999999"))
        self.assertEqual(invoke(receive), 413)
        receive.assert_not_awaited()
        scope["headers"].pop()
        self.assertEqual(invoke(AsyncMock(side_effect=asyncio.TimeoutError)), 408)

        async def revoke():
            self.enabled = False
            return {"type": "http.request", "body": b"{}"}

        self.assertEqual(invoke(revoke), 403)
